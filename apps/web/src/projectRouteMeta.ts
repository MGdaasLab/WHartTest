/**
 * 项目层模块的静态事实（零依赖叶子模块）：中文名与站内路径模板，以及由它们派生的模块 id、
 * `projectPath`（模块站内路径）与 `PROJECTS_PATH`（项目管理页路径）。
 * 「项目配置」分组下的 基本信息 / 成员与角色 复用平台层项目管理页编辑弹框的分栏面板；
 * 策略配置拆成四个子页（工具权限 / 插件权限 / 大模型 / 出网白名单，路径 `policy/<pane>`），
 * 同样复用弹框分栏面板（pages/projects/ProjectsPage.drawer.panes.tsx）；旧路径 `/policy` 由隐藏路由重定向到工具权限子页。
 * `projectRoutes.ts` 的路由表以路径模板为 path、中文名为 label，并把挪到这里的名字原样转出；
 * 页面模块（pages/project/*、pages/ProjectsPage.tsx）从这里取兜底中文名与 projectPath——都不回头 import 路由表
 * （路由表登记着页面组件，互相引用是个环）。
 */
export const PROJECT_MODULE_LABELS = {
  'project-overview': '项目概览',
  'project-versions': '版本控制',
  'project-repos': '代码仓库',
  'project-secrets': '凭据配置',
  'project-environments': '环境',
  'project-settings': '基本信息',
  'project-members': '成员管理',
  // 策略配置的四个子页：中文条目名与原页内页签名（PROJECTS_COPY.drawer.tabs）一致。
  'project-policy-tools': 'MCP与skill',
  'project-policy-plugins': '插件管理',
  'project-policy-models': '模型控制',
  'project-policy-outbound': '访问名单',
  // 旧单页路径（深链兼容）：隐藏路由重定向到 policy/tools，侧栏不再出现。
  'project-policy': '策略配置',
} as const;

export type ProjectModuleLabelKey = keyof typeof PROJECT_MODULE_LABELS;

/** 模块 id → 站内路径模板（不含 /app 前缀，路由层统一拼 base）；键必须与中文名表是同一组模块。 */
export const PROJECT_MODULE_PATHS = {
  'project-overview': '/projects/:projectId/overview',
  'project-versions': '/projects/:projectId/versions',
  'project-repos': '/projects/:projectId/repos',
  'project-secrets': '/projects/:projectId/secrets',
  'project-environments': '/projects/:projectId/environments',
  'project-settings': '/projects/:projectId/settings',
  'project-members': '/projects/:projectId/members',
  'project-policy-tools': '/projects/:projectId/policy/tools',
  'project-policy-plugins': '/projects/:projectId/policy/plugins',
  'project-policy-models': '/projects/:projectId/policy/models',
  'project-policy-outbound': '/projects/:projectId/policy/outbound',
  'project-policy': '/projects/:projectId/policy',
} as const satisfies Record<ProjectModuleLabelKey, string>;

/** 项目模块 id（= 项目路由 id）：project-overview / project-versions / project-repos / project-secrets / project-environments / project-settings / project-members / project-policy-{tools,plugins,models,outbound}，另有深链兼容的隐藏模块 project-policy。 */
export type ProjectModuleId = keyof typeof PROJECT_MODULE_PATHS;

export const PROJECT_MODULE_IDS: readonly ProjectModuleId[] = Object.keys(PROJECT_MODULE_PATHS) as ProjectModuleId[];

/** 项目管理页路径：「进入项目」的来处，也是顶栏项目切换器与不可用页「返回项目管理」的落点。 */
export const PROJECTS_PATH = '/projects';

/** 项目层插件页路径固定前缀段：`/projects/:projectId/p/<slug>`。 */
export const PROJECT_PLUGIN_SEGMENT = 'p';

/** 项目 id 规范（与服务端 create_project 的校验一致）：小写字母、数字、连字符。 */
export const PROJECT_ID_PATTERN = /^[a-z0-9-]+$/;

/** 项目层插件 slug 规范：小写字母/数字开头，允许点/下划线/连字符。 */
const PROJECT_PLUGIN_SLUG_PATTERN = /^[a-z0-9][a-z0-9._-]{0,63}$/;

/** 模块段：路径模板的最后一段（overview / versions / … / policy / tools / plugins / models / outbound）。 */
export function moduleSegment(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1);
}

/** 路径模板里 `:projectId` 之后的部分（`/overview`、`/policy/tools`…）：解析与 projectPath 都以它为键，
 *  两段式模块（策略子页）不会和单段路径撞车（`/projects/:id/tools` 不解析到任何模块）。 */
const PROJECT_ID_TEMPLATE = '/projects/:projectId';

function moduleSubPath(moduleId: ProjectModuleId): string {
  return PROJECT_MODULE_PATHS[moduleId].slice(PROJECT_ID_TEMPLATE.length);
}

const MODULE_BY_SUBPATH: Readonly<Record<string, ProjectModuleId>> = Object.fromEntries(
  PROJECT_MODULE_IDS.map((id) => [moduleSubPath(id), id] as const),
);

function decodeSegmentSafe(segment: string): string {
  try {
    return decodeURIComponent(segment);
  } catch {
    return '';
  }
}

/** 项目模块的站内路径（不含 /app 前缀，路由层统一拼 base）。 */
export function projectPath(projectId: string, moduleId: ProjectModuleId): string {
  return `${PROJECTS_PATH}/${encodeURIComponent(projectId)}${moduleSubPath(moduleId)}`;
}

/** 项目层插件页站内路径：`/projects/:projectId/p/<slug>`。 */
export function projectPluginPath(projectId: string, slug: string): string {
  return `${PROJECTS_PATH}/${encodeURIComponent(projectId)}/${PROJECT_PLUGIN_SEGMENT}/${encodeURIComponent(slug)}`;
}

export interface ParsedProjectLayerPath {
  projectId: string;
  moduleId?: ProjectModuleId;
  pluginSlug?: string;
}

/**
 * 解析项目层站内路径（barePath，不含 /app、query、hash）：
 * - 三段 `/projects/<projectId>/<内置模块>` → `{ projectId, moduleId }`
 * - 四段 `/projects/<projectId>/<两段模块>`（如 `policy/tools`）→ `{ projectId, moduleId }`
 * - 四段 `/projects/<projectId>/p/<slug>` → `{ projectId, pluginSlug }`
 * - 其余（含两段 `/projects/<id>`）返回 null。
 */
export function parseProjectLayerPath(barePath: string): ParsedProjectLayerPath | null {
  const parts = barePath.split('/');
  if (parts[0] !== '' || parts[1] !== 'projects') return null;
  if (parts.length === 4 || parts.length === 5) {
    const projectId = decodeSegmentSafe(parts[2]);
    if (!PROJECT_ID_PATTERN.test(projectId)) return null;
    // 项目层插件页（/p/<slug>）优先；其余按模块子路径解析（单段模块与 policy/tools 这类两段模块）。
    if (parts.length === 5 && parts[3] === PROJECT_PLUGIN_SEGMENT) {
      const pluginSlug = decodeSegmentSafe(parts[4]);
      if (!PROJECT_PLUGIN_SLUG_PATTERN.test(pluginSlug)) return null;
      return { projectId, pluginSlug };
    }
    const subPath = parts.length === 4 ? `/${parts[3]}` : `/${parts[3]}/${parts[4]}`;
    const moduleId = MODULE_BY_SUBPATH[subPath];
    return moduleId ? { projectId, moduleId } : null;
  }
  return null;
}

/** 模块 id → 中文名；未登记的 id 返回空串。 */
export function projectModuleLabel(moduleId: string): string {
  const labels: Partial<Record<string, string>> = PROJECT_MODULE_LABELS;
  return labels[moduleId] ?? '';
}
