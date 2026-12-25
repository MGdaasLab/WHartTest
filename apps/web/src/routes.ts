import type { ComponentType } from 'react';
import type { CompositionResponse } from '@wharttest/ui-plugin-sdk';
import { sortSlotItems } from '@wharttest/ui-kit';
import { ChatPage, DashboardPage, LoginPage, PluginMarketPage, ProjectsPage } from './pages';
import { NodesPane } from './pages/nodes/NodesPane';
import { NotificationsPane } from './pages/notifications/NotificationsPane';
import { LlmLogsPane } from './pages/security/LlmLogsPane';
import { OperationLogsPane } from './pages/security/OperationLogsPane';
import {
  ApiKeyEntry,
  AppearanceEntry,
  ApprovalsEntry,
  McpServerEntry,
  QuickChatEntry,
} from './pages/personal-settings/PersonalSettingsEntry';
import { DataStoragePane } from './pages/settings/panes/storage/DataStoragePane';
import { McpServersPane } from './pages/settings/panes/mcp/McpServersPane';
import { McpOAuthAuthorizePage } from './pages/oauth/McpOAuthAuthorizePage';
import { ModelConfigPane } from './pages/settings/panes/models/ModelConfigPane';
import { OrgManagementPane } from './pages/settings/panes/orgs/OrgManagementPane';
import { WorkflowSopsPane } from './pages/settings/panes/sops/WorkflowSopsPane';
import { RuntimeEnvPane } from './pages/settings/panes/runtime/RuntimeEnvPane';
import { SkillsPane } from './pages/settings/panes/skills/SkillsPane';
import { RoleManagementPane } from './pages/settings/panes/roles/RoleManagementPane';
import { UserManagementPane } from './pages/settings/panes/users/UserManagementPane';
import { matchProjectRoute } from './projectRoutes';
import {
  buildProjectPluginNavEntries,
  pluginIdOfContribution,
  pluginOwnerOf,
  readPathValue,
  readPlacement,
  resolvePluginNavItemKey,
} from './host/projectPluginSlugs';
import type { PluginNavEntry, PluginNavPlacement } from './host/projectPluginSlugs';
import { toRoutePath } from './router';

export { buildProjectPluginNavEntries, pluginIdOfContribution, resolvePluginNavItemKey };
export type { PluginNavEntry, PluginNavPlacement };

export interface AppRoute {
  /** 稳定页面 id（插件 / 埋点 / 冒烟用例依赖它）。 */
  id: string;
  label: string;
  /** 站内路径（不含 /app 前缀，路由层统一拼 base）。 */
  path: string;
  component: ComponentType;
  /** 侧栏图标 id（默认与路由 id 相同）。 */
  navIcon?: string;
  /**
   * 页面契约（docs/FRONTEND-PLUGIN-CONTRACT.md 第 4 节）：
   * 形如 page.projects@1 / settings.users@1 / settings.roles@1，
   * 页面渲染时通过 PageContractProvider 下发给插件子树，
   * 插件据此决定挂载 page.tab / settings.section 等扩展点。
   */
  contract: string;
  /** 模块插件门控（对应插件市场 marketId，走 CompositionProvider 判定）。 */
  pluginId?: string;
  /**
   * 菜单能力位门控（WHTEST-722 / WHTEST-727 / WHTEST-1076，统一「按页面实际可读权限显隐菜单」）：
   * 服务端 uiCapabilities 预计算的能力位，声明后至少持有一个才展示侧栏菜单（多个为「或」）。
   * 取值是操作级点（docs/PERMISSION-ACTIONS.md §2），对齐页面主数据的只读接口权限：各菜单按对应资源的 view 点，
   * 管理类动作在服务端已蕴含同资源 view，写入口仍由各页面按 create / edit / delete 等动作点显隐。
   * 仅 project.view 的只读用户不持有这些 view 点，看不到智能中心 / 系统管理等越权菜单（WHTEST-1076 口径不回退）。
   * 不写过渡别名（project.write / *.manage 等）：别名只在完整持有时才由服务端双发，新角色只拿单个按钮的点时不下发。
   * 前端只读能力位、不判权（C1）；未声明的菜单不受门控（仪表盘 / 外观等个人偏好页）。
   */
  capability?: string | readonly string[];
  badge?: string;
  /** 不出现在侧栏（登录页、详情页等以深链进入）。 */
  hidden?: boolean;
}

/**
 * 菜单能力位门控判定（WHTEST-722 / WHTEST-727）：未声明 capability 的路由恒展示；
 * 声明后至少持有一个能力位才展示（多个为「或」）。composition 未下发时 can 一律返回 false，
 * 门控菜单先隐藏、服务端确认后再出现（fail-closed，与模块插件门控同口径）。
 */
export function routeCapabilityHeld(
  route: { capability?: string | readonly string[] },
  can: (uiCapabilityFlag: string) => boolean,
): boolean {
  const required = route.capability;
  if (!required) return true;
  if (typeof required === 'string') return can(required);
  return required.some((flag) => can(flag));
}

/**
 * 页面路由：平台层 21 个模块（仪表盘 / 项目管理 / 执行节点 / 通知管理 / 插件市场 / LLM 对话 + 13 个设置页 + 操作日志 + 登录），
 * 登录默认页为 /app/projects，不再有平台门户页。
 * 项目层 4 个模块（/projects/:projectId/{overview,versions,repos,secrets}）是带参数的静态路由，
 * 登记在 projectRoutes.ts，由 matchStaticRoute 在静态路径表与历史别名都未命中后回落匹配；
 * 平台层与项目层共用同一个壳层（host/AppShell.tsx），只是侧栏分组与内容不同。
 * 插件页面（Jira 等）不在这里，走 composition 下发的 composition.routes。
 * 前端只装配、不判权（C1）：菜单显隐统一走 capability 声明的服务端 uiCapabilities 能力位
 * （WHTEST-722 / WHTEST-727 / WHTEST-1076，判定见 routeCapabilityHeld），声明对齐页面主数据的只读接口权限——
 * 无权限不展示菜单；各组菜单按对应资源的操作级 view 点声明，仅 project.view 的只读用户不持有这些点，
 * 看不到智能中心 / 系统管理等越权菜单（WHTEST-1076 口径不回退）；治理 / 通知 / 节点等只读用户保留可浏览菜单，
 * 写入口仍由各页面按动作点显隐，读写的最终判定永远在服务端路由的 _require_permission。
 * 无只读权限点的个人偏好路由（仪表盘 / 外观 / 对话形象）不声明 capability。
 * 表用 `as const satisfies` 声明：路由 id 保留字面量类型，host/i18n.ts 的英文标签表以它为键，漏配即编译错误。
 */
/**
 * 治理三页（成员 / 组织 / 角色）的读口径是 any（WHTEST-730）：本模块的 view 点，或任一治理资源的写动作
 * （与服务端 _USERS_READ_POINTS / _ORGS_READ_POINTS / _ROLES_READ_POINTS 同口径）；只读点仍只放行本模块。
 * 导出供角色详情面板的「成员」入口复用同一口径（WHTEST-1204），不再另立旧别名清单。
 */
export const GOVERNANCE_WRITE_POINTS = [
  'user.create',
  'user.edit',
  'user.export',
  'user.delete',
  'org.create',
  'org.edit',
  'org.export',
  'org.delete',
  'role.create',
  'role.edit',
  'role.delete',
] as const;

export const ROUTES = [
  { id: 'dashboard', label: '仪表盘', path: '/dashboard', component: DashboardPage, contract: 'page.dashboard@1' },
  {
    id: 'projects',
    label: '项目管理',
    path: '/projects',
    component: ProjectsPage,
    contract: 'page.projects@1',
    capability: 'project.view',
  },
  {
    id: 'langgraph-chat',
    label: 'LLM对话',
    path: '/chat',
    component: ChatPage,
    contract: 'page.langgraph-chat@1',
    hidden: true,
  },
  {
    id: 'plugin-market',
    label: '插件市场',
    path: '/plugin-market',
    component: PluginMarketPage,
    contract: 'page.plugin-market@1',
    // 权限注册表把插件与授权两个资源都归在 plugin-market 菜单：持其一只读点即可见（浏览接口本身随 project.view）。
    capability: ['plugin.view', 'license.view'],
  },
  // ---- 执行节点 & 通知管理（执行节点一级主菜单直达；通知管理归入「系统管理」子菜单，路由不变；保留历史页面契约 services.nodes@1 / services.notifications@1） ----
  {
    id: 'notifications',
    label: '通知管理',
    path: '/notifications',
    component: NotificationsPane,
    contract: 'services.notifications@1',
    // WHTEST-727：通道 / 规则 / 发送记录只读接口按 notification.view 放行，
    // 只读用户保留菜单可浏览，写入口仍由通知管理页按 notification.edit 显隐。
    capability: ['notification.view', 'notification.edit'],
  },
  {
    id: 'nodes',
    label: '执行节点',
    path: '/nodes',
    component: NodesPane,
    contract: 'services.nodes@1',
    // WHTEST-727：节点列表只读接口是 any 口径（node.view ∪ 管理类动作 ∪ node.exec），持其一即可见。
    capability: ['node.view', 'node.create', 'node.edit', 'node.delete', 'node.exec'],
  },
  // ---- 设置类页面：13 个平台设置页 ----
  {
    id: 'settings-users',
    label: '用户管理',
    path: '/settings/users',
    component: UserManagementPane,
    contract: 'settings.users@1',
    // WHTEST-727 / WHTEST-730：成员列表只读接口按 user.view 或任一治理资源写动作放行（服务端 _USERS_READ_POINTS），
    // 菜单显隐对齐实际可读权限，只读用户保留菜单可浏览，写入口由页面按 user.create / edit / export / delete 显隐。
    capability: ['user.view', ...GOVERNANCE_WRITE_POINTS],
  },
  {
    id: 'settings-orgs',
    label: '组织管理',
    path: '/settings/orgs',
    component: OrgManagementPane,
    contract: 'settings.orgs@1',
    // WHTEST-727 / WHTEST-730：组织列表只读接口按 org.view 或任一治理资源写动作放行（服务端 _ORGS_READ_POINTS）。
    capability: ['org.view', ...GOVERNANCE_WRITE_POINTS],
  },
  {
    id: 'settings-roles',
    label: '角色权限',
    path: '/settings/roles',
    component: RoleManagementPane,
    contract: 'settings.roles@1',
    // WHTEST-727 / WHTEST-730：角色列表只读接口按 role.view 或任一治理资源写动作放行（服务端 _ROLES_READ_POINTS）。
    capability: ['role.view', ...GOVERNANCE_WRITE_POINTS],
  },
  {
    id: 'settings-apikeys',
    label: 'API 密钥',
    path: '/settings/apikeys',
    component: ApiKeyEntry,
    contract: 'settings.apikeys@1',
    // API Key 是个人凭据（只看 / 只管自己创建的），登录即可，不设权限点。
    // 已收进账号设置弹窗（不再占侧栏 / 账户菜单条目位）：hidden 只挡侧栏 / 分组渲染，
    // 深链 /settings/apikeys 与命令面板（账户组）仍可达——命中即停在进来前那一页并打开弹窗的对应分区。
    hidden: true,
  },
  {
    id: 'settings-models',
    label: '模型配置',
    path: '/settings/models',
    component: ModelConfigPane,
    contract: 'settings.models@1',
    // WHTEST-1076：模型配置属智能中心管理读，只读接口收口 ai.model.view（仅 project.view 的用户不展示该菜单；
    // 对话选模型器走 project_scope 只读口径，不依赖本菜单）。
    capability: 'ai.model.view',
  },
  // ---- 模型请求日志（归入「智能中心」分组，保留历史深链 /security/llm-logs 与契约 security.llmlogs@1） ----
  {
    id: 'security-llmlogs',
    label: '模型请求',
    path: '/security/llm-logs',
    component: LlmLogsPane,
    contract: 'security.llmlogs@1',
    capability: 'llmlog.read',
  },
  {
    id: 'settings-mcp',
    label: 'MCP',
    path: '/settings/mcp',
    component: McpServersPane,
    contract: 'settings.mcp@1',
    // WHTEST-1076：MCP 清单 / 工具 / 平台 MCP 只读收口 ai.mcp.view；仅 project.view 不展示。
    capability: 'ai.mcp.view',
  },
  {
    id: 'settings-mcp-server',
    label: 'MCP 服务器',
    path: '/settings/mcp-server',
    component: McpServerEntry,
    contract: 'settings.mcp-server@1',
    // 平台对外暴露的 MCP 服务器，已收进账号设置弹窗；端点与个人令牌登录即可（令牌按用户隔离），
    // 服务启停与对外工具开关是全局配置，分区内部仍按 ai.mcp.view / ai.mcp.edit 显隐。
    hidden: true,
  },
  {
    id: 'settings-skills',
    label: 'Skills',
    path: '/settings/skills',
    component: SkillsPane,
    contract: 'settings.skills@1',
    // WHTEST-1076：Skills 清单 / 详情 / 文件只读收口 ai.skill.view；仅 project.view 不展示。
    capability: 'ai.skill.view',
  },
  {
    id: 'settings-approvals',
    label: '工具默认权限',
    path: '/settings/approvals',
    component: ApprovalsEntry,
    contract: 'settings.approvals@1',
    // 工具审批规则是按用户隔离的个人偏好，登录即可，不设权限点。
    // 已收进账号设置弹窗（不再占智能中心子菜单位）：hidden 只挡侧栏 / 分组渲染，
    // 深链 /settings/approvals 与命令面板（账户组）仍可达——命中即打开弹窗的对应分区。
    hidden: true,
  },
  {
    id: 'settings-sops',
    label: '流程 SOP',
    path: '/settings/sops',
    component: WorkflowSopsPane,
    contract: 'settings.sops@1',
    // WHTEST-1076：流程 SOP 管理列表 / 详情只读收口 sop.view；仅 project.view 不展示。
    capability: 'sop.view',
  },
  // ---- 账号设置的深链落点：外观与语言 / 对话形象已收进右上角头像菜单的「账号设置」弹窗，不再是独立页面 ----
  // 两条地址只为深链 / 书签 / 通知里的链接保留：命中后停在原来那一页并打开弹窗的对应分区（组件见 PersonalSettingsEntry）。
  // 它们是个人设置，登录即可，不声明 capability；hidden 只挡侧栏 / 分组渲染（入口在账户菜单与命令面板的账户组）。
  {
    id: 'settings-appearance',
    label: '外观与语言',
    path: '/settings/appearance',
    component: AppearanceEntry,
    contract: 'settings.appearance@1',
    hidden: true,
  },
  {
    id: 'settings-quickchat',
    label: '对话形象',
    path: '/settings/quickchat',
    component: QuickChatEntry,
    contract: 'settings.quickchat@1',
    // 入口位置 / 形象选择 / 默认模型与提示词展示均为本人快捷对话配置（服务端 quickchat-config 登录即可读写本人配置）；
    // 快捷对话的浮窗与顶栏入口本身按个人 ai.chat 能力显隐，与这条深链落点无关。
    hidden: true,
  },
  {
    id: 'settings-storage',
    label: '存储与数据',
    path: '/settings/storage',
    component: DataStoragePane,
    contract: 'settings.storage@1',
    // WHTEST-1076：数据库状态 / UI 存储只读接口是 view ∪ edit 口径；仅 project.view 不展示。
    capability: ['system.config.view', 'system.config.edit'],
  },
  {
    id: 'settings-runtime',
    label: '环境依赖',
    path: '/settings/runtime',
    component: RuntimeEnvPane,
    contract: 'settings.runtime@1',
    // WHTEST-727：环境依赖只读接口是 system.config.view ∪ edit 口径，只读用户保留菜单。
    capability: ['system.config.view', 'system.config.edit'],
  },
  // ---- 系统操作日志（归入「系统管理」分组，保留历史深链 /security/oplogs 与契约 security.oplogs@1） ----
  {
    id: 'security-oplogs',
    label: '操作日志',
    path: '/security/oplogs',
    component: OperationLogsPane,
    contract: 'security.oplogs@1',
    capability: 'oplog.read',
  },
  // ---- OAuth 授权确认页 & 登录页（深链进入，不进侧栏） ----
  {
    id: 'oauth-authorize',
    label: 'MCP 授权确认',
    path: '/oauth/authorize',
    component: McpOAuthAuthorizePage,
    contract: 'page.oauth-authorize@1',
    hidden: true,
  },
  { id: 'login', label: '登录', path: '/login', component: LoginPage, contract: 'page.login@1', hidden: true },
] as const satisfies readonly AppRoute[];

export const ROUTE_BY_ID: Record<string, AppRoute> = Object.fromEntries(
  ROUTES.map((route) => [route.id, route]),
);

/** 登录后 / 根路径默认页：项目管理（原型 PLATFORM_NAV 的「项目」组首项）。 */
export const DEFAULT_ROUTE: AppRoute = ROUTE_BY_ID.projects;

export const ROUTE_BY_PATH: Record<string, AppRoute> = Object.fromEntries(
  ROUTES.map((route) => [route.path, route]),
);

/** 路径归一化：去掉 /app 基址、query/hash、尾斜杠；空路径视为根（实现在 router.ts，这里原样转出给既有调用方）。 */
export { toRoutePath };

/**
 * 历史路径别名：页面 id 与现行 path 保持不变，只把旧入口/旧深链解析到同一页面。
 * - /langgraph-chat 是 LLM 对话页（id=langgraph-chat）的旧路径，现行路径为 /chat；
 * - /langgraph-chat/<子路径> 同样归一到该页面，避免旧书签、旧侧栏链接落到 404。
 */
export const LEGACY_ROUTE_ALIASES: Record<string, string> = {
  '/langgraph-chat': 'langgraph-chat',
};

/** 按历史别名解析路由（未命中返回 null）。 */
export function matchLegacyRoute(path: string): AppRoute | null {
  const bare = toRoutePath(path);
  for (const [legacyPath, routeId] of Object.entries(LEGACY_ROUTE_ALIASES)) {
    if (bare !== legacyPath && !bare.startsWith(legacyPath + '/')) continue;
    return ROUTE_BY_ID[routeId] ?? null;
  }
  return null;
}

/**
 * 本地静态路由匹配（最高优先级）：命中返回路由，未命中返回 null。
 * 根路径 / 回落到默认页（项目管理），历史别名路径回落到对应页面，保持深链兼容；
 * 最后回落到项目层参数路由（/projects/:projectId/<模块>，见 projectRoutes.ts）。
 * 注意命中的项目路由 path 是带 :projectId 的模板，真实地址要自己拼（projectRoutes.projectPath）。
 */
export function matchStaticRoute(path: string): AppRoute | null {
  const bare = toRoutePath(path);
  if (bare === '/') return DEFAULT_ROUTE;
  return ROUTE_BY_PATH[bare] || matchLegacyRoute(bare) || (matchProjectRoute(bare)?.route ?? null);
}

/**
 * 把 composition 的平台层插件页面合并成导航条目：
 * - nav.item 贡献项按 order -> id 排序，携带服务端下发的 placement（独立一级菜单或任意平台分组子菜单）；
 * - 与本地静态路由同路径的条目不重复展示（宿主路由优先）；
 * - 仅有 composition route、没有 nav.item 的插件页用 route/menu 兜底，避免不可达；
 * - 停用插件服务端已不下发，前端不再过滤。
 */
export function buildPluginNavEntries(composition?: CompositionResponse | null): PluginNavEntry[] {
  if (!composition) return [];
  const routes = composition.routes ?? [];
  const staticPaths = new Set<string>(ROUTES.map((route) => route.path));
  /** 宿主自有路径：平台静态路由，或项目层参数路由的真实地址（/projects/<id>/<模块>）——插件页不得与之重名。 */
  const isHostPath = (path: string) => staticPaths.has(path) || matchProjectRoute(path) !== null;
  const menuById = new Map((composition.menu ?? []).map((item) => [item.id, item]));
  const pageRouteItems = sortSlotItems(composition.slots?.['page.route'] ?? []);
  const pageRouteItemById = new Map(pageRouteItems.map((item) => [item.id, item]));
  const pageRouteItemByPath = new Map<string, (typeof pageRouteItems)[number]>();
  const pageRouteItemByOwner = new Map<string, (typeof pageRouteItems)[number]>();
  for (const item of pageRouteItems) {
    const owner = pluginOwnerOf(item.id, item.data);
    if (!pageRouteItemByOwner.has(owner)) pageRouteItemByOwner.set(owner, item);
    const rawItemPath = readPathValue(item.path) || readPathValue((item.data ?? {}).path);
    if (rawItemPath) {
      const normalized = toRoutePath(rawItemPath);
      if (!pageRouteItemByPath.has(normalized)) pageRouteItemByPath.set(normalized, item);
    }
  }

  const entries: PluginNavEntry[] = [];
  const seenPaths = new Set<string>();
  const usedEntryIds = new Set<string>();

  const pushEntry = (entry: PluginNavEntry, fallbackEntryId: string) => {
    if (!entry.path || isHostPath(entry.path) || seenPaths.has(entry.path)) return;
    seenPaths.add(entry.path);
    let entryId = entry.id;
    if (usedEntryIds.has(entryId)) {
      entryId = !usedEntryIds.has(fallbackEntryId) ? fallbackEntryId : `${entry.id}#${entry.path}`;
    }
    usedEntryIds.add(entryId);
    entries.push({ ...entry, id: entryId });
  };

  for (const item of sortSlotItems(composition.slots?.['nav.item'] ?? [])) {
    const owner = pluginOwnerOf(item.id, item.data);
    const explicitRawPath = readPathValue(item.path) || readPathValue((item.data ?? {}).path);
    const explicitPath = explicitRawPath ? toRoutePath(explicitRawPath) : '';
    const routeItem = explicitPath
      ? pageRouteItemByPath.get(explicitPath)
      : pageRouteItemByOwner.get(owner);
    const route = explicitPath
      ? routes.find((candidate) => toRoutePath(candidate.path) === explicitPath) ??
        (routeItem ? routes.find((candidate) => candidate.page === routeItem.id) : undefined)
      : (routeItem ? routes.find((candidate) => candidate.page === routeItem.id) : undefined) ??
        routes.find((candidate) => pluginIdOfContribution(candidate.page) === owner);
    const rawPath =
      explicitRawPath ||
      readPathValue(routeItem?.path) ||
      readPathValue((routeItem?.data ?? {}).path) ||
      readPathValue(route?.path);
    const path = rawPath ? toRoutePath(rawPath) : '';
    const label =
      item.label ||
      routeItem?.label ||
      (route ? menuById.get(route.page)?.label : undefined) ||
      route?.page ||
      path;
    const placement = readPlacement(item.data, routeItem?.data, 'platform');
    pushEntry(
      {
        id: route?.page || routeItem?.id || item.id,
        label,
        path,
        pluginId: owner,
        page: route?.page || routeItem?.id || item.id,
        contract: route?.contract || routeItem?.contract || item.contract,
        order: typeof item.order === 'number' ? item.order : 100,
        scope: 'platform',
        placement,
      },
      item.id,
    );
  }

  // 兜底：只存在于 composition 的插件页（没有 nav.item）也要可达。
  for (const route of routes) {
    const path = toRoutePath(route.path);
    if (isHostPath(path) || seenPaths.has(path)) continue;
    const routeItem = pageRouteItemById.get(route.page);
    const owner = pluginOwnerOf(route.page, routeItem?.data);
    const menu = menuById.get(route.page);
    const placement = readPlacement(routeItem?.data, undefined, 'platform');
    pushEntry(
      {
        id: route.page,
        label: menu?.label || routeItem?.label || route.page,
        path,
        pluginId: owner,
        page: route.page,
        contract: route.contract,
        order: menu?.order ?? routeItem?.order ?? 1000,
        scope: 'platform',
        placement,
      },
      route.page,
    );
  }

  return entries.sort((a, b) => {
    const orderDiff = a.order - b.order;
    if (orderDiff !== 0) return orderDiff;
    return a.id.localeCompare(b.id);
  });
}

/** 路径是否命中 composition 下发的平台层插件页面。 */
export function matchPluginRoute(
  composition: CompositionResponse | null | undefined,
  path: string,
): PluginNavEntry | null {
  const bare = toRoutePath(path);
  return buildPluginNavEntries(composition).find((entry) => entry.path === bare) ?? null;
}

/** 匹配项目层插件页面（`/projects/:projectId/p/<slug>`）。 */
export function matchProjectPluginRoute(
  composition: CompositionResponse | null | undefined,
  projectId: string,
  slug: string,
): PluginNavEntry | null {
  return buildProjectPluginNavEntries(composition, projectId).find((entry) => entry.slug === slug) ?? null;
}

export type NavTier = 'workspace' | 'capability' | 'governance';

export interface NavGroup {
  /** 分组稳定 key（拖拽排序 / 持久化 wharttest.navOrder 用，与原型 PLATFORM_NAV[].key 一致）。 */
  key: string;
  /** 中文分组名，同时作为 i18n 键（见 host/i18n.ts 的 GROUP_LABELS_EN）。 */
  label: string;
  /** 分组图标 id（NavIcon：gauge / grid / sparkles / nodes / package / users / sliders）。 */
  icon: string;
  items: string[];
  /** 视觉分组层级：默认排序下相邻不同层级间渲染 1px 极淡分隔线（用户自定义拖拽后自动隐藏）。 */
  tier?: NavTier;
  /**
   * 单条目分组默认不渲染右列子菜单（点击分组直接进入该条目，如仪表盘 / 项目管理 / 执行节点 / 插件市场）；
   * 若某分组显式声明此标志，即使受权限过滤后仅剩一个条目也常驻右列子菜单。
   */
  alwaysShowSubnav?: boolean;
  /** 右列子菜单内的展示型小节（如系统管理里的「运维管理」）：仅视觉父级，不参与顺序记忆 / 高亮 / 命令面板。 */
  sections?: readonly NavGroupSection[];
}

/**
 * 右列子菜单小节标题（纯展示）：不可点击、不可拖拽，标题插在小节条目当前排序的最前面一条之前，
 * 小节条目统一缩进（样式见 host/SubnavSection.css）。label 是中文原文，作为 i18n 键查 GROUP_LABELS_EN。
 */
export interface NavGroupSection {
  label: string;
  /** 小节包含的条目 id（与所在分组 items 的子集）。 */
  items: readonly string[];
}

/** `as const` 声明的分组表形态：与 NavGroup 相同，只是条目为只读数组（字面量 id 保留给 i18n 键类型）。 */
type ConstNavGroup = Omit<NavGroup, 'items'> & { items: readonly string[] };

/**
 * 平台层双列侧栏的分组主菜单（六组，按「工作区 → 核心能力 → 平台治理」自上而下递减）：
 * - 工作区：仪表盘 / 项目管理（点击直达）
 * - 核心能力：智能中心（模型 → 模型请求 → MCP → Skills → 流程 SOP）/ 插件市场 / 执行节点
 * - 平台治理：系统管理（通知管理打头，「用户与权限」小节 用户管理 → 组织管理 → 角色权限 随后，末位「运维管理」小节收纳 存储与数据 → 环境依赖 → 操作日志；原「用户管理」一级分组整体并入本组）
 *   这里只放平台级设置：个人的外观与语言 / 对话形象 / 通知设置在右上角头像菜单的「账号设置」弹窗里，不占侧栏菜单位。
 * 单条目分组不渲染右列 144px 子菜单，最大化内容画布；多条目分组在右列常驻渲染当前组条目（.subnav）。
 * 「操作日志」「模型请求」仍保留 /security/oplogs 与 /security/llm-logs 及 security.oplogs@1 / security.llmlogs@1 兼容，「执行节点」「通知管理」仍保留 services.*@1 契约兼容（通知管理曾是单条目一级分组，现归入系统管理子菜单，路由 /notifications 不变；存储与数据 / 环境依赖 / 操作日志在系统管理子菜单内以「运维管理」小节展示，路由同样不变）。
 * 表用 `as const satisfies` 声明：分组名保留字面量类型，host/i18n.ts 的英文表以它为键，漏配即编译错误。
 */
export const PLATFORM_NAV_GROUPS = [
  { key: 'dashboard', label: '仪表盘', icon: 'gauge', items: ['dashboard'], tier: 'workspace' },
  { key: 'workspace', label: '项目管理', icon: 'projects', items: ['projects'], tier: 'workspace' },
  {
    key: 'ai',
    label: '智能中心',
    icon: 'sparkles',
    tier: 'capability',
    items: [
      'settings-models',
      'security-llmlogs',
      'settings-mcp',
      'settings-skills',
      'settings-sops',
    ],
  },
  { key: 'plugin-market', label: '插件市场', icon: 'plugin-market', items: ['plugin-market'], tier: 'capability' },
  { key: 'nodes', label: '执行节点', icon: 'nodes', items: ['nodes'], tier: 'capability' },
  {
    key: 'system',
    label: '系统管理',
    icon: 'sliders',
    tier: 'governance',
    // 通知管理是平台级的通道 / 策略 / 发送记录，不属于账号设置：单独打头，不归任何小节；
    // 其后「用户与权限」收纳治理三条（原「用户管理」一级分组整体并入），末尾以「运维管理」小节收纳平台运维三项。
    // 两个展示型小节的条目按小节顺序排在 items 里：用户与权限 → 运维管理。
    items: [
      'notifications',
      'settings-users',
      'settings-orgs',
      'settings-roles',
      'settings-storage',
      'settings-runtime',
      'security-oplogs',
    ],
    // 右列子菜单内的展示型小节（纯视觉父级，不参与顺序记忆 / 高亮 / 命令面板）：用户与权限、运维管理。
    sections: [
      { label: '用户与权限', items: ['settings-users', 'settings-orgs', 'settings-roles'] },
      { label: '运维管理', items: ['settings-storage', 'settings-runtime', 'security-oplogs'] },
    ],
  },
] as const satisfies readonly ConstNavGroup[];

/** 侧栏插件分组标题（第 3 条需求：单独分组「插件」）。 */
export const PLUGIN_NAV_GROUP_LABEL = '插件';

/*
 * 项目层路由与分组（projectRoutes.ts）经本模块转出，调用方只需依赖 routes。
 * projectRoutes.ts 对本模块只能 `import type`（两边互相引用），所以实现必须留在那边。
 */
export {
  PROJECT_MODULE_IDS,
  PROJECT_NAV_GROUPS,
  PROJECT_PLUGIN_SEGMENT,
  PROJECT_ROUTES,
  PROJECT_ROUTE_BY_ID,
  matchProjectRoute,
  parseProjectLayerPath,
  projectPath,
  projectPluginPath,
} from './projectRoutes';
export type {
  ParsedProjectLayerPath,
  ProjectModuleId,
  ProjectRoute,
  ProjectRouteMatch,
} from './projectRoutes';
