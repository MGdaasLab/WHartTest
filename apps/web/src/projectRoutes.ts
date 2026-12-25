import type { AppRoute, NavGroup } from './routes';
import { PROJECT_MODULE_LABELS, PROJECT_MODULE_PATHS } from './projectRouteMeta';
import type { ProjectModuleId } from './projectRouteMeta';
import { OverviewPage } from './pages/project/overview/OverviewPage';
import { ReposPage } from './pages/project/repos/ReposPage';
import { MembersPage } from './pages/project/members/MembersPage';
import {
  PolicyOutboundPage,
  PolicyPluginsPage,
  PolicyModelsPage,
  PolicyRedirect,
  PolicyToolsPage,
} from './pages/project/policy/PolicyPage';
import { SecretsPage } from './pages/project/secrets/SecretsPage';
import { EnvironmentsPage } from './pages/project/environments/EnvironmentsPage';
import { SettingsPage } from './pages/project/settings/SettingsPage';
import { VersionsPage } from './pages/project/versions/VersionsPage';

// 模块 id、站内路径与项目管理页路径在零依赖的 projectRouteMeta.ts（页面模块从那里取，不回头 import 本表）；
// 本表对外的名字一个不少：挪走的从叶子原样转出，既有调用方不必改。
export {
  PROJECT_MODULE_IDS,
  PROJECT_PLUGIN_SEGMENT,
  PROJECTS_PATH,
  parseProjectLayerPath,
  projectPath,
  projectPluginPath,
} from './projectRouteMeta';
export type { ProjectModuleId } from './projectRouteMeta';
export type { ParsedProjectLayerPath } from './projectRouteMeta';

/**
 * 项目层路由与侧栏分组：/app/projects/:projectId/<模块>。
 *
 * - 8 个模块都已是真实页面：项目概览 / 版本控制 / 代码仓库 / 凭据配置 / 环境（pages/project/overview、versions、repos、secrets、environments），
 *   以及「项目配置」下按能力位显隐的 基本信息 / 成员与角色 / 策略配置（pages/project/settings、members、policy，
 *   复用平台层项目管理页编辑弹框的分栏面板与请求）；策略配置在页内不再分页签，拆成四个子页
 *   （工具权限 / 插件权限 / 大模型 / 出网白名单，路径 policy/<pane>），旧路径 /policy 由隐藏路由重定向到 tools 子页；
 *   后续模块在 projectRouteMeta.ts 登记中文名与路径模板、在这里登记路由并挂进分组，
 *   壳层（host/AppShell.tsx）按表派生侧栏，不必再改。
 * - 前端静态路由，不进 composition；routes.ts 的 matchStaticRoute 在「静态路径表 → 历史别名」
 *   都未命中后回落到 matchProjectRoute。三段式与策略子页的四段式（policy/<pane>）都认，
 *   两段式 /app/projects/:id 由 404 回落页承接。
 * - 前端只装配、不判权：菜单按操作级能力位显隐（docs/PERMISSION-ACTIONS.md §2，AppShell.isVisible 统一门控，
 *   写入口的最终判定仍在服务端）：版本控制 / 代码仓库 / 凭据配置 / 成员与角色 / 策略配置按各资源的 view 点
 *   （project.version / repo / secret / member / policy 的 view，只读用户进的是没有写按钮的只读页；
 *   策略配置的四个子页共用同一查看点 project.policy.view），
 *   基本信息按 project.edit；不读过渡别名 project.write / *.manage（别名只在完整持有时才由服务端双发）。
 *   仅 project.view 的只读用户不持有这些点，整个「项目配置」分组不出现，只剩项目概览（project.overview 不设点）。
 * - 循环依赖约束：本模块对 routes.ts 只能 `import type`，模块顶层不得读取 ROUTES / ROUTE_BY_ID /
 *   PLATFORM_NAV_GROUPS（routes.ts → 本模块 → pages/project/* → … → routes.ts 是一个环）。
 *   本表登记着页面组件，页面模块不回头 import 本表：中文名、路径模板、projectPath 都在零依赖的 projectRouteMeta.ts。
 * - 表用 `as const satisfies` 声明：路由 id 与分组 label 保留字面量类型，host/i18n.ts 的英文标签表
 *   以它们为键，漏配即编译错误。路由 id 必须是已登记的模块 id（英文标签按模块 id 要求）。
 */
export const PROJECT_ROUTES = [
  {
    id: 'project-overview',
    label: PROJECT_MODULE_LABELS['project-overview'],
    path: PROJECT_MODULE_PATHS['project-overview'],
    component: OverviewPage,
    contract: 'project.overview@1',
  },
  {
    id: 'project-versions',
    label: PROJECT_MODULE_LABELS['project-versions'],
    path: PROJECT_MODULE_PATHS['project-versions'],
    component: VersionsPage,
    contract: 'project.versions@1',
    // 版本数据本身（列表 / 变更集）按 project.view 可读（概览版本卡与顶栏切换器同源）；页面入口按版本查看点显隐，
    // 写入口在页面内按 project.version.manage 显隐。
    capability: ['project.version.view'],
  },
  {
    id: 'project-repos',
    label: PROJECT_MODULE_LABELS['project-repos'],
    path: PROJECT_MODULE_PATHS['project-repos'],
    component: ReposPage,
    contract: 'project.repos@1',
    capability: ['project.repo.view'],
  },
  {
    id: 'project-secrets',
    label: PROJECT_MODULE_LABELS['project-secrets'],
    path: PROJECT_MODULE_PATHS['project-secrets'],
    component: SecretsPage,
    contract: 'project.secrets@1',
    // 密钥页只读的是列表元数据（值只写不读）：按 project.secret.view 进页面，录入 / 轮换 / 删除另需 secret.manage（无超集）。
    capability: ['project.secret.view'],
  },
  {
    id: 'project-environments',
    label: PROJECT_MODULE_LABELS['project-environments'],
    path: PROJECT_MODULE_PATHS['project-environments'],
    component: EnvironmentsPage,
    contract: 'project.environments@1',
    // 环境是项目级数据：页面入口按环境查看点显隐，写入口在页面内按 project.environment.manage 显隐。
    capability: ['project.environment.view'],
  },
  {
    id: 'project-settings',
    label: PROJECT_MODULE_LABELS['project-settings'],
    path: PROJECT_MODULE_PATHS['project-settings'],
    component: SettingsPage,
    contract: 'project.settings@1',
    // 基本信息页的读就是项目详情（随 project.view），入口只给可编辑者：按 project.edit 显隐。
    capability: ['project.edit'],
  },
  {
    id: 'project-members',
    label: PROJECT_MODULE_LABELS['project-members'],
    path: PROJECT_MODULE_PATHS['project-members'],
    component: MembersPage,
    contract: 'project.members@1',
    // 成员名单只读视图按 project.member.view 进页面，增删改另需 project.member.manage。
    capability: ['project.member.view'],
  },
  {
    id: 'project-policy-tools',
    label: PROJECT_MODULE_LABELS['project-policy-tools'],
    path: PROJECT_MODULE_PATHS['project-policy-tools'],
    component: PolicyToolsPage,
    contract: 'project.policy@1',
    // 四个子页（工具 / 插件 / 大模型 / 出网白名单）共用同一查看点 project.policy.view，
    // 只读用户进的是没有写按钮的只读页；改策略另需 project.policy.manage（页内写按钮按它显隐）。
    capability: ['project.policy.view'],
  },
  {
    id: 'project-policy-plugins',
    label: PROJECT_MODULE_LABELS['project-policy-plugins'],
    path: PROJECT_MODULE_PATHS['project-policy-plugins'],
    component: PolicyPluginsPage,
    contract: 'project.policy@1',
    capability: ['project.policy.view'],
  },
  {
    id: 'project-policy-models',
    label: PROJECT_MODULE_LABELS['project-policy-models'],
    path: PROJECT_MODULE_PATHS['project-policy-models'],
    component: PolicyModelsPage,
    contract: 'project.policy@1',
    capability: ['project.policy.view'],
  },
  {
    id: 'project-policy-outbound',
    label: PROJECT_MODULE_LABELS['project-policy-outbound'],
    path: PROJECT_MODULE_PATHS['project-policy-outbound'],
    component: PolicyOutboundPage,
    contract: 'project.policy@1',
    capability: ['project.policy.view'],
  },
  {
    // 深链兼容：旧单页 /policy 重定向到工具权限子页（客户端 replace，不发任何写请求）；
    // hidden 只挡侧栏，路由仍可命中。
    id: 'project-policy',
    label: PROJECT_MODULE_LABELS['project-policy'],
    path: PROJECT_MODULE_PATHS['project-policy'],
    component: PolicyRedirect,
    contract: 'project.policy@1',
    capability: ['project.policy.view'],
    hidden: true,
  },
] as const satisfies readonly (AppRoute & { id: ProjectModuleId })[];

export type ProjectRoute = (typeof PROJECT_ROUTES)[number];

export const PROJECT_ROUTE_BY_ID: Readonly<Record<string, ProjectRoute>> = Object.fromEntries(
  PROJECT_ROUTES.map((route) => [route.id, route] as const),
);

/** 模块子路径 → 路由：`:projectId` 之后的部分（`/overview`、`/policy/tools`…），与 projectRouteMeta 的解析同键。 */
const PROJECT_ID_TEMPLATE = '/projects/:projectId';

const ROUTE_BY_SUBPATH: Readonly<Record<string, AppRoute>> = Object.fromEntries(
  PROJECT_ROUTES.map((route) => [route.path.slice(PROJECT_ID_TEMPLATE.length), route] as const),
);

/** 项目 id 规范（与服务端 create_project 的校验一致）：小写字母、数字、连字符。 */
const PROJECT_ID_PATTERN = /^[a-z0-9-]+$/;

function decodeSegment(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return '';
  }
}

export interface ProjectRouteMatch {
  /** PROJECT_ROUTES 里的稳定对象（path 是带 :projectId 的模板，真实地址用 params 自己拼）。 */
  route: AppRoute;
  params: { projectId: string };
}

/**
 * 匹配项目层路由：入参是 toRoutePath 的结果（不含 /app 基址、query、hash 与尾斜杠）。
 * 认三段 `/projects/<projectId>/<模块>` 与策略子页的四段 `/projects/<projectId>/policy/<pane>`，
 * projectId 符合规范且模块子路径在白名单内，否则 null。
 */
export function matchProjectRoute(barePath: string): ProjectRouteMatch | null {
  const parts = barePath.split('/');
  if ((parts.length !== 4 && parts.length !== 5) || parts[0] !== '' || parts[1] !== 'projects') return null;
  const projectId = decodeSegment(parts[2]);
  if (!PROJECT_ID_PATTERN.test(projectId)) return null;
  const subPath = parts.length === 4 ? `/${parts[3]}` : `/${parts[3]}/${parts[4]}`;
  const route = ROUTE_BY_SUBPATH[subPath];
  return route ? { route, params: { projectId } } : null;
}

/** NavGroup 的只读形态：分组表用 as const 声明以保留字面量 label，条目必须是已登记的项目模块。 */
type ConstNavGroup = Omit<NavGroup, 'items'> & { items: readonly ProjectModuleId[] };

/**
 * 项目层双列侧栏的分组主菜单：项目概览 / 项目配置（基本信息、成员管理、版本控制、代码仓库、凭据配置、
 * 策略配置的四个子页：MCP与skill / 插件管理 / 模型控制 / 访问名单）/ 环境。
 * 各条按资源的操作级能力位显隐（WHTEST-728）：只查看详情（仅 project.view）的用户整个「项目配置」分组不出现，
 * 空分组在壳层被过滤（AppShell 只渲染有条目的分组）。
 * 「项目概览」是单条目分组，与平台层「项目管理」一致——点击分组直接进入，不渲染右列子菜单；
 * 「项目配置」是多条件目分组，右列常驻。分组名同时是 i18n 键（host/i18n.ts 的 GROUP_LABELS_EN）。
 */
export const PROJECT_NAV_GROUPS = [
  {
    key: 'project-overview',
    label: '项目概览',
    icon: 'project-overview',
    items: ['project-overview'],
  },
  {
    key: 'project-environments',
    label: '环境',
    icon: 'project-environments',
    items: ['project-environments'],
  },
  {
    key: 'project-config',
    label: '项目配置',
    icon: 'project-config',
    items: [
      'project-settings',
      'project-members',
      'project-versions',
      'project-repos',
      'project-secrets',
      'project-policy-tools',
      'project-policy-plugins',
      'project-policy-models',
      'project-policy-outbound',
    ],
    // 右列子菜单的展示型小节「策略配置」（对齐平台层「系统管理」组的 sections 先例）：纯视觉父级，
    // 不参与顺序记忆 / 高亮 / 命令面板；标题插在小节首条之前、四条统一缩进（host/SubnavSection.css）。
    sections: [
      {
        label: '研发配置',
        items: ['project-versions', 'project-repos', 'project-secrets'],
      },
      {
        label: '策略配置',
        items: [
          'project-policy-tools',
          'project-policy-plugins',
          'project-policy-models',
          'project-policy-outbound',
        ],
      },
    ],
  },
] as const satisfies readonly ConstNavGroup[];

export type ProjectGroupId = (typeof PROJECT_NAV_GROUPS)[number]['key'];
