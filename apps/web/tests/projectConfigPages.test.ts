/**
 * 项目层「项目配置」分组下的配置页（基本信息 / 成员与角色 / 策略配置，`/projects/:projectId/{settings,members,policy/*}`）：
 * 它们与平台层项目管理页的编辑弹框编辑同一份数据源（项目详情 / 成员 / 策略 / 项目私有模型）。
 * 策略配置在页内不再分页签：拆成四个子页（工具权限 / 插件权限 / 大模型 / 出网白名单，路径 `policy/<pane>`），
 * 侧栏「项目配置」组以展示型小节「策略配置」收纳四条；旧单页 `/policy` 是隐藏路由，命中即重定向到 tools 子页。
 *
 * 这里沿用仓库读源码断言的写法锁住：
 * - 模块登记在零依赖的 projectRouteMeta.ts（中文名 / 路径模板），路由表按操作级能力位声明 capability
 *   （docs/PERMISSION-ACTIONS.md §2：基本信息=project.edit、成员与角色=project.member.view、策略配置=project.policy.view、
 *   版本控制=project.version.view、代码仓库=project.repo.view、凭据配置=project.secret.view；
 *   AppShell.isVisible 统一门控，仅持 project.view 的只读用户这些条目都不显示、前端不另判权限）；
 * - 分组顺序：基本信息、成员管理、版本控制、代码仓库、凭据配置、策略配置四子页；英文标签齐全、图标齐备；
 * - 各页只从 useProjectLayer() 取项目与门控、按 key={projectId} 重挂、不回头 import 门控 / 路由表（循环依赖）；
 * - 两处编辑的同一份数据：草稿逻辑只在 ProjectsPage.drawer.hooks.ts 写一遍，弹框与页面都用它；保存成功后写回项目层缓存
 *   并广播项目变化（列表 / 弹框下次打开读到新值）；保存失败走 configErrors 的双语映射；
 * - 新增文件里没有 any / ts-ignore。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { routeLabel } from '../src/host/i18n.ts';
import { PROJECTS_COPY } from '../src/pages/projects/ProjectsPage.i18n.ts';
import {
  PROJECT_MODULE_IDS,
  PROJECT_MODULE_LABELS,
  PROJECT_MODULE_PATHS,
  parseProjectLayerPath,
  projectPath,
} from '../src/projectRouteMeta.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (...parts: string[]) => fs.readFileSync(path.join(webSrc, ...parts), 'utf8');

const NEW_MODULES = ['project-settings', 'project-members'] as const;
/** 策略配置拆出的四个子页（页内页签取消后，中文条目名与 PROJECTS_COPY.drawer.tabs 一致）。 */
const POLICY_MODULES = ['project-policy-tools', 'project-policy-plugins', 'project-policy-models', 'project-policy-outbound'] as const;
/** 旧单页 /policy：隐藏路由，命中即重定向到 tools 子页（深链兼容）。 */
const POLICY_LEGACY_ID = 'project-policy';
const EXPECTED: Record<(typeof NEW_MODULES)[number] | (typeof POLICY_MODULES)[number], { label: string; path: string; capability: string[]; en: string }> = {
  'project-settings': { label: '基本信息', path: '/projects/:projectId/settings', capability: ['project.edit'], en: 'Basic info' },
  'project-members': { label: '成员管理', path: '/projects/:projectId/members', capability: ['project.member.view'], en: 'Members' },
  'project-policy-tools': { label: 'MCP与skill', path: '/projects/:projectId/policy/tools', capability: ['project.policy.view'], en: 'MCP & Skills' },
  'project-policy-plugins': { label: '插件管理', path: '/projects/:projectId/policy/plugins', capability: ['project.policy.view'], en: 'Plugins' },
  'project-policy-models': { label: '模型控制', path: '/projects/:projectId/policy/models', capability: ['project.policy.view'], en: 'Model Control' },
  'project-policy-outbound': { label: '访问名单', path: '/projects/:projectId/policy/outbound', capability: ['project.policy.view'], en: 'Access List' },
};

/* ---------- 抽出路由表与分组表（页面组件以 null 占位；中文名与路径模板来自真实的零依赖叶子） ---------- */
const routesSrc = read('projectRoutes.ts');
const routesStart = routesSrc.indexOf('export const PROJECT_ROUTES = [');
const routesEnd = routesSrc.indexOf('] as const satisfies readonly (AppRoute & { id: ProjectModuleId })[];');
assert.ok(routesStart >= 0 && routesEnd > routesStart, 'projectRoutes.ts 里找不到 PROJECT_ROUTES 表');
const routesLiteral = routesSrc
  .slice(routesStart + 'export const PROJECT_ROUTES = '.length, routesEnd + 1)
  .replace(/component: [A-Za-z0-9_]+/g, 'component: null');
interface TestRoute {
  id: string;
  label: string;
  path: string;
  contract: string;
  capability?: string | readonly string[];
  hidden?: boolean;
}
const PROJECT_ROUTES = new Function(
  'PROJECT_MODULE_LABELS',
  'PROJECT_MODULE_PATHS',
  'return ' + stripTypeScriptTypes(routesLiteral) + ';',
)(PROJECT_MODULE_LABELS, PROJECT_MODULE_PATHS) as TestRoute[];
const routeById = new Map(PROJECT_ROUTES.map((route) => [route.id, route]));

const groupsStart = routesSrc.indexOf('export const PROJECT_NAV_GROUPS = [');
const groupsEnd = routesSrc.indexOf('] as const satisfies readonly ConstNavGroup[];');
assert.ok(groupsStart >= 0 && groupsEnd > groupsStart, 'projectRoutes.ts 里找不到 PROJECT_NAV_GROUPS 表');
const PROJECT_NAV_GROUPS = new Function(
  'return ' + stripTypeScriptTypes(routesSrc.slice(groupsStart + 'export const PROJECT_NAV_GROUPS = '.length, groupsEnd + 1)) + ';',
)() as { key: string; items: string[]; sections?: { label: string; items: string[] }[] }[];

/* ---------- 抽出 routeCapabilityHeld 纯函数（routes.ts 依赖 React 组件，不能直接 import） ---------- */
const platformRoutesSrc = read('routes.ts');
const fnStart = platformRoutesSrc.indexOf('export function routeCapabilityHeld(');
const fnEnd = platformRoutesSrc.indexOf('\n}', fnStart);
assert.ok(fnStart >= 0 && fnEnd > fnStart, 'routes.ts 里找不到 routeCapabilityHeld');
const routeCapabilityHeld = new Function(
  stripTypeScriptTypes(platformRoutesSrc.slice(fnStart, fnEnd + 2).replace('export function', 'function')) +
    '\nreturn routeCapabilityHeld;',
)() as (route: { capability?: string | readonly string[] }, can: (flag: string) => boolean) => boolean;
const canWith = (flags: string[]) => (flag: string) => flags.includes(flag);

/* ---------- 新增的三页与共用件 ---------- */
const pages = {
  settings: read('pages/project/settings/SettingsPage.tsx'),
  members: read('pages/project/members/MembersPage.tsx'),
  policy: read('pages/project/policy/PolicyPage.tsx'),
  frame: read('pages/project/settings/ProjectConfigFrame.tsx'),
  hooks: read('pages/projects/ProjectsPage.drawer.hooks.ts'),
  drawer: read('pages/projects/ProjectsPage.drawer.tsx'),
};
const NEW_PAGE_FILES = [
  'pages/project/settings/SettingsPage.tsx',
  'pages/project/settings/ProjectConfigFrame.tsx',
  'pages/project/members/MembersPage.tsx',
  'pages/project/policy/PolicyPage.tsx',
  'pages/projects/ProjectsPage.drawer.hooks.ts',
];

test('模块登记在 projectRouteMeta：中文名、路径模板，projectPath / parseProjectLayerPath 两头都认', () => {
  for (const id of NEW_MODULES) {
    assert.equal(PROJECT_MODULE_LABELS[id], EXPECTED[id].label, id);
    assert.equal(PROJECT_MODULE_PATHS[id], EXPECTED[id].path, id);
    assert.ok(PROJECT_MODULE_IDS.includes(id), id + ' 应在 PROJECT_MODULE_IDS 里');
    const segment = EXPECTED[id].path.slice(EXPECTED[id].path.lastIndexOf('/') + 1);
    assert.equal(projectPath('demo', id), '/projects/demo/' + segment, id);
    assert.deepEqual(parseProjectLayerPath('/projects/demo/' + segment), { projectId: 'demo', moduleId: id }, id);
  }
  // 策略子页是两段式模块（policy/<pane>）：projectPath 拼全子路径，解析两头都认。
  for (const id of POLICY_MODULES) {
    assert.equal(PROJECT_MODULE_LABELS[id], EXPECTED[id].label, id);
    assert.equal(PROJECT_MODULE_PATHS[id], EXPECTED[id].path, id);
    assert.ok(PROJECT_MODULE_IDS.includes(id), id + ' 应在 PROJECT_MODULE_IDS 里');
    const subPath = EXPECTED[id].path.slice('/projects/:projectId'.length);
    assert.equal(projectPath('demo', id), '/projects/demo' + subPath, id);
    assert.deepEqual(parseProjectLayerPath('/projects/demo' + subPath), { projectId: 'demo', moduleId: id }, id);
  }
  // 子段不与单段路径撞车：/projects/demo/tools 不解析到任何模块（只有 policy/<pane> 两段式才认），
  // 未登记的 pane 也解析不到；旧单页 /policy 仍解析到隐藏模块（深链重定向入口）。
  assert.equal(parseProjectLayerPath('/projects/demo/tools'), null, 'tools 单段不应解析到模块');
  assert.equal(parseProjectLayerPath('/projects/demo/policy/unknown'), null, '未登记的 pane 不解析');
  assert.deepEqual(
    parseProjectLayerPath('/projects/demo/policy'),
    { projectId: 'demo', moduleId: POLICY_LEGACY_ID },
    '旧单页路径应解析到隐藏模块 project-policy',
  );
  // 全部模块的路径模板互不相同、:projectId 后的子路径互不相同（解析以子路径为键）。
  const subPaths = PROJECT_MODULE_IDS.map((id) => PROJECT_MODULE_PATHS[id].slice('/projects/:projectId'.length));
  assert.equal(new Set(subPaths).size, PROJECT_MODULE_IDS.length);
});

test('路由表：各模块的 id / 中文名 / 路径 / 页面契约，capability 分别是 project.edit / member.view / policy.view', () => {
  const contracts: Record<string, string> = {
    'project-settings': 'project.settings@1',
    'project-members': 'project.members@1',
    'project-policy-tools': 'project.policy@1',
    'project-policy-plugins': 'project.policy@1',
    'project-policy-models': 'project.policy@1',
    'project-policy-outbound': 'project.policy@1',
  };
  for (const id of [...NEW_MODULES, ...POLICY_MODULES]) {
    const route = routeById.get(id);
    assert.ok(route, 'PROJECT_ROUTES 里应有 ' + id);
    assert.equal(route.label, EXPECTED[id].label, id);
    assert.equal(route.path, EXPECTED[id].path, id);
    assert.equal(route.contract, contracts[id], id);
    assert.deepEqual(route.capability, EXPECTED[id].capability, id);
    // 路由条目登记的是真实页面组件，不是占位页。
    assert.match(routesSrc, new RegExp("id: '" + id + "',[\\s\\S]*?component: [A-Z][A-Za-z]+Page,"), id);
  }
  // WHTEST-728：版本控制 / 代码仓库 / 凭据配置 / 环境按各资源的 view 点显隐（只读用户进只读页）；项目概览不设点。
  assert.deepEqual(routeById.get('project-versions')!.capability, ['project.version.view'], 'project-versions');
  assert.deepEqual(routeById.get('project-repos')!.capability, ['project.repo.view'], 'project-repos');
  assert.deepEqual(routeById.get('project-secrets')!.capability, ['project.secret.view'], 'project-secrets');
  assert.deepEqual(
    routeById.get('project-environments')!.capability,
    ['project.environment.view'],
    'project-environments',
  );
  assert.equal(routeById.get('project-overview')?.capability, undefined, 'project-overview 不声明 capability');
  assert.equal(PROJECT_ROUTES.length, 12);
  // 旧单页 /policy 是隐藏路由：深链兼容（命中即重定向到 tools 子页），不进侧栏。
  const legacy = routeById.get(POLICY_LEGACY_ID);
  assert.ok(legacy, 'PROJECT_ROUTES 里应有旧单页隐藏路由 ' + POLICY_LEGACY_ID);
  assert.equal(legacy.path, '/projects/:projectId/policy');
  assert.equal(legacy.contract, 'project.policy@1');
  assert.deepEqual(legacy.capability, ['project.policy.view']);
  assert.equal(legacy.hidden, true, '旧单页应声明 hidden（只挡侧栏）');
  assert.match(routesSrc, /component: PolicyRedirect/, '旧单页组件应是重定向壳 PolicyRedirect');
});

test('capability 门控：仅 project.view 的只读用户这些配置页都看不到，各能力位的持有者各见其项', () => {
  const READONLY_CAPS = ['project.view', 'export', 'ai.chat'];
  for (const id of [...NEW_MODULES, ...POLICY_MODULES]) {
    const route = routeById.get(id);
    assert.ok(route, id);
    assert.equal(routeCapabilityHeld(route, canWith(READONLY_CAPS)), false, id + ' 不应对只读用户展示');
    assert.equal(routeCapabilityHeld(route, canWith(EXPECTED[id].capability)), true, id + ' 应对其能力位持有者展示');
  }
  // WHTEST-728：仅持 project.view 的用户同样看不到版本控制 / 代码仓库 / 凭据配置 / 环境；能力位互不隐含。
  for (const id of ['project-versions', 'project-repos', 'project-secrets', 'project-environments'] as const) {
    assert.equal(routeCapabilityHeld(routeById.get(id)!, canWith(READONLY_CAPS)), false, id + ' 不应对只读用户展示');
  }
  // 只读用户（只持某资源的 view 点）能进对应的只读页，看不到别的资源。
  assert.equal(routeCapabilityHeld(routeById.get('project-members')!, canWith(['project.member.view'])), true);
  assert.equal(routeCapabilityHeld(routeById.get('project-members')!, canWith(['project.policy.view'])), false);
  // 策略配置四个子页是同一查看点 project.policy.view 的四个条目：持查看点四个都进，缺了都进不来。
  for (const id of POLICY_MODULES) {
    assert.equal(routeCapabilityHeld(routeById.get(id)!, canWith(['project.policy.view'])), true, id);
    assert.equal(routeCapabilityHeld(routeById.get(id)!, canWith(['project.member.view'])), false, id);
  }
  assert.equal(routeCapabilityHeld(routeById.get('project-secrets')!, canWith(['project.secret.view'])), true);
  assert.equal(routeCapabilityHeld(routeById.get('project-secrets')!, canWith(['project.repo.view'])), false);
  // 基本信息只给可编辑者：成员 / 策略的只读与管理持有者都看不到入口，可编辑者看不到另两页。
  assert.equal(routeCapabilityHeld(routeById.get('project-settings')!, canWith(['project.member.manage'])), false);
  assert.equal(routeCapabilityHeld(routeById.get('project-settings')!, canWith(['project.policy.view'])), false);
  assert.equal(routeCapabilityHeld(routeById.get('project-members')!, canWith(['project.edit'])), false);
  assert.equal(routeCapabilityHeld(routeById.get('project-policy-tools')!, canWith(['project.edit'])), false);
  // 过渡别名不再点亮任何菜单：别名只在完整持有全部操作级点时才由服务端双发，只拿单个按钮新点的角色拿不到。
  for (const id of [
    ...NEW_MODULES,
    ...POLICY_MODULES,
    POLICY_LEGACY_ID,
    'project-versions',
    'project-repos',
    'project-secrets',
    'project-environments',
  ] as const) {
    assert.equal(
      routeCapabilityHeld(routeById.get(id)!, canWith(['project.write'])),
      false,
      id + ' 不应被过渡别名 project.write 点亮',
    );
  }
  // composition 未下发时 fail-closed。
  assert.equal(routeCapabilityHeld(routeById.get('project-policy-tools')!, () => false), false);
});

test('「项目配置」分组顺序：基本信息、成员管理、版本控制、代码仓库、凭据配置、策略配置四个子页', () => {
  const group = PROJECT_NAV_GROUPS.find((item) => item.key === 'project-config');
  assert.ok(group, '应有 project-config 分组');
  // 基本信息第一、成员管理第二、版本控制第三（默认顺序；已拖拽自定义的账号走 navOrder 记忆、不受默认值影响）。
  assert.equal(group.items[0], 'project-settings', '第一项应为基本信息');
  assert.equal(group.items[1], 'project-members', '第二项应为成员管理');
  assert.equal(group.items[2], 'project-versions', '第三项应为版本控制');
  assert.deepEqual(group.items, [
    'project-settings',
    'project-members',
    'project-versions',
    'project-repos',
    'project-secrets',
    'project-policy-tools',
    'project-policy-plugins',
    'project-policy-models',
    'project-policy-outbound',
  ]);
  // 策略配置四个子页收纳在展示型小节「策略配置」下（对齐平台层系统管理组的 sections 先例）：
  // 纯视觉父级（不参与顺序记忆 / 高亮 / 命令面板），条目是分组 items 的子集，旧单页不在分组里。
  assert.deepEqual(group.sections, [
    {
      label: '研发配置',
      items: ['project-versions', 'project-repos', 'project-secrets'],
    },
    {
      label: '策略配置',
      items: ['project-policy-tools', 'project-policy-plugins', 'project-policy-models', 'project-policy-outbound'],
    },
  ]);
  for (const section of group.sections ?? []) {
    for (const id of section.items) {
      assert.ok(group.items.includes(id), id + ' 应在分组 items 里');
      assert.ok(routeById.has(id), id);
    }
  }
  assert.equal(group.items.includes(POLICY_LEGACY_ID), false, '旧单页不进侧栏分组');
  // 分组里的每一条都是已登记的路由。
  for (const id of group.items) assert.ok(routeById.has(id), id);
  // 其余分组不受影响：项目概览 / 环境仍是单条目分组，分组表的三组顺序不变。
  const overviewGroup = PROJECT_NAV_GROUPS.find((item) => item.key === 'project-overview');
  assert.ok(overviewGroup, '应有 project-overview 分组');
  assert.deepEqual(overviewGroup.items, ['project-overview']);
  assert.deepEqual(
    PROJECT_NAV_GROUPS.map((item) => item.key),
    ['project-overview', 'project-environments', 'project-config'],
  );
  const envGroup = PROJECT_NAV_GROUPS.find((item) => item.key === 'project-environments');
  assert.ok(envGroup, '应有 project-environments 分组');
  assert.deepEqual(envGroup.items, ['project-environments']);
});

test('英文标签齐全：各模块在宿主词典里都有英文（不回落中文），侧栏图标齐备', () => {
  for (const id of [...NEW_MODULES, ...POLICY_MODULES]) {
    assert.equal(routeLabel('en', id, PROJECT_MODULE_LABELS[id]), EXPECTED[id].en, id);
    assert.equal(routeLabel('zh', id, PROJECT_MODULE_LABELS[id]), EXPECTED[id].label, id);
  }
  // 全部模块在英文模式下都不回落中文（漏配即编译错误，这里再把运行时结果锁住）。
  for (const id of PROJECT_MODULE_IDS) {
    const en = routeLabel('en', id, PROJECT_MODULE_LABELS[id]);
    assert.notEqual(en, PROJECT_MODULE_LABELS[id], id + ' 缺英文标签');
    assert.ok(en.length > 0, id);
  }
  const navIcon = read('host/NavIcon.tsx');
  for (const id of [...NEW_MODULES, ...POLICY_MODULES]) assert.match(navIcon, new RegExp("^  '" + id + "': ", 'm'), id + ' 缺侧栏图标');
});

test('各页只从 useProjectLayer() 取项目与门控、按 key={projectId} 重挂、不 import 门控与路由表', () => {
  for (const [name, source] of [
    ['settings', pages.settings],
    ['members', pages.members],
    ['policy', pages.policy],
  ] as const) {
    assert.match(source, /import \{ useProjectLayer \} from '\.\.\/\.\.\/\.\.\/host\/projectLayerContext';/, name);
    assert.match(source, /export function \w+Page\(\) \{\s*const \{ projectId \} = useProjectLayer\(\);\s*return <\w+PageBody[^>]*key=\{projectId \?\? ''\} \/>;\s*\}/, name);
    assert.match(source, /const \{ projectId, project \} = useProjectLayer\(\);/, name);
    assert.doesNotMatch(source, /from '[^']*(?:ProjectLayer|projectRoutes)'/, name + ' 不得 import 门控 / 路由表（循环依赖）');
    assert.doesNotMatch(source, /useComposition|can\('project\./, name + ' 页面不直接读能力位（写入口统一经 useConfigCaps）');
  }
  // 策略配置拆成四个子页路由组件 + 旧单页 /policy 的重定向壳（replace 到 tools 子页，不发写请求）。
  for (const name of ['PolicyToolsPage', 'PolicyPluginsPage', 'PolicyModelsPage', 'PolicyOutboundPage']) {
    assert.match(pages.policy, new RegExp('export function ' + name + '\\(\\) \\{'), name);
  }
  assert.match(pages.policy, /export function PolicyRedirect\(\) \{/, '旧路径重定向壳');
  assert.match(pages.policy, /navigate\(projectPath\(projectId, 'project-policy-tools'\), true\)/, '重定向落到工具权限子页（replace）');
});

test('按钮级权限：三页的写入口按 project.edit / member.manage / policy.manage 显隐，没有写能力位时页框不渲染保存条（只读视图）', () => {
  assert.match(pages.settings, /import \{ useConfigCaps \} from '\.\.\/shared\/useConfigCaps';/);
  assert.match(pages.members, /import \{ useConfigCaps \} from '\.\.\/shared\/useConfigCaps';/);
  assert.match(pages.policy, /import \{ useConfigCaps \} from '\.\.\/shared\/useConfigCaps';/);

  assert.match(pages.settings, /const \{ canEditProject \} = useConfigCaps\(\);/);
  assert.match(pages.settings, /editable=\{canEditProject\}/);
  assert.match(pages.settings, /canEdit=\{canEditProject\}/);
  assert.match(pages.settings, /if \(!saved \|\| !dirty \|\| busy \|\| !canEditProject\) return;/);

  assert.match(pages.members, /const \{ canManageMembers \} = useConfigCaps\(\);/);
  assert.match(pages.members, /editable=\{canManageMembers\}/);
  assert.match(pages.members, /canManage=\{canManageMembers\}/);
  assert.match(pages.members, /if \(!project \|\| !draft\.dirty \|\| busy \|\| !canManageMembers\) return;/);

  assert.match(pages.policy, /const \{ canManagePolicy \} = useConfigCaps\(\);/);
  assert.match(pages.policy, /canEdit: canManagePolicy,/);
  assert.match(pages.policy, /editable=\{canManagePolicy\}/);
  assert.match(pages.policy, /if \(!project \|\| !draft\.dirty \|\| busy \|\| blockedHint \|\| !canManagePolicy\) return;/);
  // 目录未就绪的保存拦截只落在插件权限子页（只有它写 plugins 字段，其余子页保存的是快照原值）。
  assert.match(pages.policy, /pane === 'plugins' &&/, '空自定义插件范围的拦截只应落在插件权限子页');

  // 页框：editable 缺省 true（保持既有调用方行为），false 时整条保存 / 重置不渲染。
  assert.match(pages.frame, /editable\?: boolean;/);
  assert.match(pages.frame, /editable = true,/);
  assert.match(pages.frame, /\{editable \? \(\s*<div className="prj-drawer-foot pc-form-foot">/);

  // 三页不再把写能力写死成字面量 true，也不读旧的模块级点 project.write。
  for (const [name, source] of [['settings', pages.settings], ['members', pages.members], ['policy', pages.policy]] as const) {
    assert.doesNotMatch(source, /^\s*can(Edit|Manage)$/m, name + ' 不得把写能力写死为 true');
    assert.doesNotMatch(source, /can(Edit|Manage): true,/, name + ' 不得把写能力写死为 true');
    assert.doesNotMatch(source, /project\.write/, name + ' 不读旧模块级点 project.write');
  }
});

test('页面复用项目管理弹框的分栏面板与既有请求函数', () => {
  assert.match(pages.settings, /import \{ BasicTabPane \} from '\.\.\/\.\.\/projects\/ProjectsPage\.drawer\.panes';/);
  assert.match(pages.settings, /projectsApi\.update\(saved\.id, \{/);
  assert.match(pages.settings, /mode="edit"/);
  assert.match(pages.members, /import \{ MembersTabPane \} from '\.\.\/\.\.\/projects\/ProjectsPage\.drawer\.panes';/);
  assert.match(pages.members, /useProjectPolicyOptions\(true\)/);
  assert.match(pages.members, /candidates=\{options\?\.users \?\? \[\]\}/);
  assert.match(pages.members, /projectsApi\.replaceMembers\(project\.id, draft\.members\)/);
  // 页内页签已取消：四个子页各自只渲染对应 pane（工具 / 插件 / 出网），大模型子页渲染 ModelsTabPane。
  assert.match(pages.policy, /pane === 'tools' \? <ToolsTabPane/);
  assert.match(pages.policy, /pane === 'plugins' \? <PluginsTabPane/);
  assert.match(pages.policy, /<ModelsTabPane/);
  // WHTEST-1092：策略配置页与项目管理弹框同源，出网白名单也要在配置页可见可改（拆分后是独立子页）。
  assert.match(pages.policy, /pane === 'outbound' \? <OutboundTabPane/);
  assert.doesNotMatch(pages.policy, /Segmented/);
  assert.doesNotMatch(pages.policy, /NodesTabPane/);
  assert.doesNotMatch(pages.policy, /'nodes'/);
  assert.match(pages.policy, /projectsApi\.updatePolicy\(project\.id, draft\.policy\)/);
  assert.match(pages.policy, /useProjectPolicyOptions\(true\)/);
  // 页面都在「项目配置」页框里：页头标题取路由表 + 宿主词典（策略子页的 moduleId 是 pane 的映射）。
  for (const [name, source] of [['settings', pages.settings], ['members', pages.members], ['policy', pages.policy]] as const) {
    assert.match(
      source,
      /<ProjectConfigFrame\s+moduleId=(?:"project-[a-z]+"|\{POLICY_MODULE_IDS(?:\[pane\]|\.models)\})\s+projectId=\{projectId\}/,
      name,
    );
  }
  assert.match(pages.frame, /routeLabel\(language, moduleId, projectModuleLabel\(moduleId\)\)/);
});

test('两处编辑同一份数据：草稿逻辑只在 hooks 里写一遍，弹框与页面共用', () => {
  const exportsWanted = ['useProjectMembersDraft', 'useProjectPolicyDraft', 'useProjectModels'];
  for (const name of exportsWanted) assert.ok(pages.hooks.includes('export function ' + name + '('), name);
  for (const name of exportsWanted) assert.ok(pages.drawer.includes(name + '('), '弹框应使用 ' + name);
  assert.match(pages.members, /useProjectMembersDraft\(project, \[\]\)/);
  assert.match(pages.policy, /useProjectPolicyDraft\(/);
  assert.match(pages.policy, /useProjectModels\(\{/);
  // 弹框里不再自己拉成员 / 模型列表、不再自持策略草稿：都经 hooks。
  assert.doesNotMatch(pages.drawer, /projectModelsApi\./);
  assert.doesNotMatch(pages.drawer, /projectsApi\s*\.\s*members\(/);
  assert.doesNotMatch(pages.drawer, /setPolicy\(/);
  assert.doesNotMatch(pages.drawer, /setProjectModels\(/);
  // 弹框的既有口径不变：目录未就绪的提示与保存拦截仍在弹框里（WHTEST-585）。
  assert.match(pages.drawer, /export const UNREADY_CUSTOM_PLUGINS_HINT: Record<Language, string>/);
  assert.match(pages.policy, /import \{ UNREADY_CUSTOM_PLUGINS_HINT \} from '\.\.\/\.\.\/projects\/ProjectsPage\.drawer';/);
});

test('一致性：保存成功后写回项目层缓存并广播项目变化；保存失败走 configErrors 的双语映射', () => {
  for (const [name, source] of [['settings', pages.settings], ['members', pages.members], ['policy', pages.policy]] as const) {
    assert.match(source, /notifyProjectChanged\(\{ id: /, name + ' 保存成功后应广播项目变化');
    assert.match(source, /import \{ configErrorMessage \} from '\.\.\/shared\/configErrors';/, name);
    assert.match(source, /setError\(configErrorMessage\(err, language\)\)/, name);
    assert.doesNotMatch(source, /describeError\(err/, name + ' 页面错误不走 ProjectsPage.api 的 describeError');
  }
  // 基本信息与策略页拿到的是服务端返回的项目，写回缓存；成员页拿到的是成员列表，只广播。
  assert.match(pages.settings, /cacheProjects\(\[updated\]\)/);
  assert.match(pages.policy, /cacheProjects\(\[updated\]\)/);
  assert.doesNotMatch(pages.members, /cacheProjects/);
});

test('新增文件里没有 any / ts-ignore，页面文案走 Record<Language, …> 或复用 ProjectsCopy', () => {
  for (const rel of NEW_PAGE_FILES) {
    const source = read(...rel.split('/'));
    assert.doesNotMatch(source, /:\s*any\b|<any>|as any\b|@ts-ignore|@ts-expect-error/, rel);
  }
  assert.match(pages.frame, /const FRAME_COPY: Record<Language, ProjectConfigFrameCopy>/);
  for (const [name, source] of [['settings', pages.settings], ['members', pages.members], ['policy', pages.policy]] as const) {
    assert.match(source, /import \{ PROJECTS_COPY(?:, type ProjectsCopy)? \} from '\.\.\/\.\.\/projects\/ProjectsPage\.i18n';/, name);
    assert.doesNotMatch(source, /const \w+COPY\b/, name + ' 页面不另写词典，复用 ProjectsCopy 与页框词典');
  }
});

test('WHTEST-1236：项目策略在提示语里一律叫「策略配置」（中英成对），不再叫「治理策略」', () => {
  const name = '造价（勿动）';
  // 以侧栏「项目配置 › 策略配置」的路由名为准。
  assert.equal(PROJECT_MODULE_LABELS['project-policy'], '策略配置');
  // 拆分后的四个子页条目名源自原页内页签名（PROJECTS_COPY.drawer.tabs）；tools / plugins / models /
  // outbound 四条目已随菜单改名（MCP与skill / 插件管理 / 模型控制 / 访问名单），抽屉页签同步这四个名字。
  assert.equal(PROJECT_MODULE_LABELS['project-policy-tools'], 'MCP与skill');
  assert.equal(PROJECT_MODULE_LABELS['project-policy-plugins'], '插件管理');
  assert.equal(PROJECT_MODULE_LABELS['project-policy-models'], '模型控制');
  assert.equal(PROJECT_MODULE_LABELS['project-policy-outbound'], '访问名单');
  assert.equal(PROJECTS_COPY.zh.drawer.tabs.tools, 'MCP与skill');
  assert.equal(PROJECTS_COPY.zh.drawer.tabs.plugins, '插件管理');
  assert.equal(PROJECTS_COPY.zh.drawer.tabs.models, '模型控制');
  assert.equal(PROJECTS_COPY.zh.drawer.tabs.outbound, '访问名单');
  assert.equal(PROJECTS_COPY.en.drawer.tabs.tools, 'MCP & Skills');
  assert.equal(PROJECTS_COPY.en.drawer.tabs.plugins, 'Plugins');
  assert.equal(PROJECTS_COPY.en.drawer.tabs.models, 'Model Control');
  assert.equal(PROJECTS_COPY.en.drawer.tabs.outbound, 'Access List');

  // 保存反馈：策略配置页与项目管理页编辑抽屉共用同一条，项目名照常带进提示语。
  assert.equal(PROJECTS_COPY.zh.toasts.policySaved(name), `已更新「${name}」的策略配置`);
  assert.equal(PROJECTS_COPY.en.toasts.policySaved(name), `Updated policy configuration for "${name}"`);
  assert.match(pages.policy, /toast\(copy\.toasts\.policySaved\(updated\.name\)\);/);
  const projectsPage = read('pages/projects/ProjectsPage.tsx');
  assert.match(projectsPage, /notify\(copy\.toasts\.policySaved\(project\.name\), 'success'\);/);

  // 编辑抽屉底部的两条只读提示：同一口径。
  assert.equal(
    PROJECTS_COPY.zh.drawer.readonlyPolicyHint,
    '当前账号无策略配置管理权限，工具/插件/大模型与出网白名单策略为只读。',
  );
  assert.equal(PROJECTS_COPY.zh.drawer.readonlyBasicForPolicyHint, '当前账号仅可调整策略配置，基本信息为只读。');
  assert.equal(
    PROJECTS_COPY.en.drawer.readonlyPolicyHint,
    'Policy configuration is read-only without policy management permission.',
  );
  assert.equal(
    PROJECTS_COPY.en.drawer.readonlyBasicForPolicyHint,
    'Basic project info is read-only; only policy configuration changes can be saved.',
  );

  // 整本项目管理词典里不再出现旧叫法（中文「治理策略」、英文 governance policy）：要提这一页就写「策略配置」/ policy configuration。
  const dictionary = read('pages/projects/ProjectsPage.i18n.ts');
  assert.doesNotMatch(dictionary, /治理策略/);
  assert.doesNotMatch(dictionary, /governance polic/i);

  // 中英词条对称：提示语与抽屉文案两边键一致，不漏英文。
  assert.deepEqual(Object.keys(PROJECTS_COPY.en.toasts).sort(), Object.keys(PROJECTS_COPY.zh.toasts).sort());
  assert.deepEqual(Object.keys(PROJECTS_COPY.en.drawer).sort(), Object.keys(PROJECTS_COPY.zh.drawer).sort());
});

test('插件管理子页：插件行「插件 ID · 描述」描述单行省略——修饰类只加在插件列表容器，描述带 title 悬浮看全量，其余 pane 不受影响', () => {
  const panes = read('pages/projects/ProjectsPage.drawer.panes.tsx');
  const css = read('pages/projects/ProjectsPage.drawer.css');
  // 插件列表容器带修饰类：整份文件只出现一次（工具 / 模型 / 出网等 pane 的列表容器不加，视觉保持折行）。
  assert.equal(
    panes.split('prj-card-list prj-plugin-list').length - 1,
    1,
    'prj-plugin-list 只应出现在插件 pane 的列表容器上',
  );
  // 副行结构：插件 ID（prj-mono）在前，描述文本包一层 title span（描述按界面语言取
  // displayName / displayDesc，WHTEST-2580），超宽截断后悬浮仍能看到完整描述。
  assert.match(
    panes,
    /<span className="prj-rule-sub">\s*<span className="prj-mono">\{plugin\.id\}<\/span>\s*\{displayDesc \? \(\s*<span title=\{displayDesc\}>/,
  );
  // 单行省略样式以容器限定作用域（.prj-plugin-list 内的 .prj-rule-sub），基类 .prj-rule-sub 本身不写 nowrap。
  assert.match(
    css,
    /\.prj-plugin-list \.prj-rule-sub \{[^}]*white-space: nowrap;[^}]*overflow: hidden;[^}]*text-overflow: ellipsis;/,
  );
  assert.doesNotMatch(css, /^\.prj-rule-sub \{[^}]*white-space/m, '基类 prj-rule-sub 保持折行（其它 pane 不受影响）');
});
