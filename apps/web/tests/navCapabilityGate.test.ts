/**
 * WHTEST-722 / WHTEST-727 / WHTEST-1076（WHTEST-732 缺陷链的真实代码修复）：平台静态侧栏菜单按权限显隐。
 *
 * 根因：平台层静态侧栏菜单只走模块插件门控（isHostRouteEnabled），对不带 pluginId 的宿主静态路由恒返回 true，
 * 从不读服务端 uiCapabilities —— 无权限用户也能看到插件市场等菜单（WHTEST-722）。而「无权限不展示菜单」的门控
 * 若一刀切，又会把只读接口按 view 点放行的治理 / 通知 / 节点等可浏览菜单一并隐藏，门控严于页面实际可读权限
 * （WHTEST-727）。
 *
 * 修复（统一「按页面实际可读权限显隐菜单」）：routes.ts 给每个菜单路由声明 capability（服务端 uiCapabilities
 * 能力位，多个为「或」），取值对齐页面主数据的只读接口权限；AppShell.isVisible 统一叠加 routeCapabilityHeld 判定。
 * WHTEST-1076 进一步收口：智能中心 / 系统管理等组的菜单按各资源的操作级 view 点声明（docs/PERMISSION-ACTIONS.md §2），
 * 仅 project.view 的只读用户不持有这些点，不展示越权菜单（模型 / MCP / Skills / SOP / 审批 / 存储 /
 * 环境依赖 / 版本更新 / 日志）；治理 / 通知 / 节点等仍按模块 view 点保留只读浏览（WHTEST-727 不回归）。
 * 对话形象设置页已放开为个人偏好菜单（本人快捷对话配置，服务端登录即可读写），不声明 capability。
 * 写入口由各页面按 create / edit / delete 等动作点显隐；过渡别名（plugin.manage / *.manage 等）不再写进路由表——
 * 别名只在「完整持有全部操作级点」时才由服务端双发，新角色只拿单个按钮的点时拿不到。无只读权限点的个人偏好菜单
 * （仪表盘 / 外观 / 对话形象）不声明 capability，保持常显。
 *
 * routes.ts 依赖 React 组件无法在 node 里 import，这里把 ROUTES 表（连同它展开引用的治理写动作常量）与
 * routeCapabilityHeld 原样抽出（strip 类型后实例化），回归「能力位门控判定 + 各菜单的能力位映射 + 只读用户场景 + AppShell 接线」。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

const routesSrc = fs.readFileSync(path.join(webSrc, 'routes.ts'), 'utf8');
const shellSrc = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');

/* ---------- 抽出治理写动作常量（治理三页共享读口径，ROUTES 表以展开方式引用） ---------- */
const governanceStart = routesSrc.indexOf('const GOVERNANCE_WRITE_POINTS = [');
const governanceEnd = routesSrc.indexOf('] as const;', governanceStart);
assert.ok(governanceStart >= 0 && governanceEnd > governanceStart, 'routes.ts 里找不到 GOVERNANCE_WRITE_POINTS');
const GOVERNANCE_WRITE_POINTS = new Function(
  'return ' +
    stripTypeScriptTypes(
      routesSrc.slice(governanceStart + 'const GOVERNANCE_WRITE_POINTS = '.length, governanceEnd + 1),
    ) +
    ';',
)() as string[];

/* ---------- 抽出 ROUTES 表（component 以 null 占位，只读 id / capability / hidden） ---------- */
const routesStart = routesSrc.indexOf('export const ROUTES = [');
const routesEndMarker = '] as const satisfies readonly AppRoute[];';
const routesEnd = routesSrc.indexOf(routesEndMarker);
assert.ok(routesStart >= 0 && routesEnd > routesStart, 'routes.ts 里找不到 ROUTES 表');
const routesArrayLiteral = routesSrc
  .slice(routesStart + 'export const ROUTES = '.length, routesEnd + 1)
  .replace(/component: [A-Za-z0-9_]+/g, 'component: null');
const routesArrayJs = stripTypeScriptTypes(routesArrayLiteral);
interface TestRoute {
  id: string;
  hidden?: boolean;
  capability?: string | readonly string[];
}
// strip 后是匿名数组字面量，直接作为表达式返回；治理三页的能力位以展开方式引用常量。
const ROUTES = new Function(
  'GOVERNANCE_WRITE_POINTS',
  `return ${routesArrayJs};`,
)(GOVERNANCE_WRITE_POINTS) as TestRoute[];
const routeById = new Map(ROUTES.map((route) => [route.id, route]));

/* ---------- 抽出 routeCapabilityHeld 纯函数 ---------- */
const fnStart = routesSrc.indexOf('export function routeCapabilityHeld(');
const fnEnd = routesSrc.indexOf('\n}', fnStart);
assert.ok(fnStart >= 0 && fnEnd > fnStart, 'routes.ts 里找不到 routeCapabilityHeld');
const fnJs = stripTypeScriptTypes(routesSrc.slice(fnStart, fnEnd + 2).replace('export function', 'function'));
const routeCapabilityHeld = new Function(`${fnJs}\nreturn routeCapabilityHeld;`)() as (
  route: { capability?: string | readonly string[] },
  can: (flag: string) => boolean,
) => boolean;

const canWith = (flags: string[]) => (flag: string) => flags.includes(flag);
const held = (id: string, flags: string[]) => {
  const route = routeById.get(id);
  assert.ok(route, `ROUTES 里应有 ${id}`);
  return routeCapabilityHeld(route, canWith(flags));
};

/** 只读用户的真实能力位：服务端对仅持 project.view 的角色发布 project.view / export / ai.chat。 */
const READONLY_CAPS = ['project.view', 'export', 'ai.chat'];

const AI_CENTER_IDS = [
  'settings-models',
  'security-llmlogs',
  'settings-mcp',
  'settings-skills',
  'settings-sops',
] as const;
const SYSTEM_IDS = ['settings-storage', 'settings-runtime'] as const;

test('未声明 capability 的菜单不受门控（个人偏好页等常显）', () => {
  assert.equal(routeCapabilityHeld({}, canWith([])), true);
  assert.equal(routeCapabilityHeld({ capability: undefined }, canWith([])), true);
});

test('单能力位——持有才展示，缺失即隐藏', () => {
  assert.equal(routeCapabilityHeld({ capability: 'role.view' }, canWith(['role.view'])), true);
  assert.equal(routeCapabilityHeld({ capability: 'role.view' }, canWith([])), false);
  assert.equal(routeCapabilityHeld({ capability: 'role.view' }, canWith(['project.view'])), false);
});

test('多能力位为「或」——持其一即展示，全缺才隐藏', () => {
  const route = { capability: ['plugin.view', 'license.view'] as const };
  assert.equal(routeCapabilityHeld(route, canWith(['plugin.view'])), true);
  assert.equal(routeCapabilityHeld(route, canWith(['license.view'])), true);
  assert.equal(routeCapabilityHeld(route, canWith(['project.view'])), false);
  assert.equal(routeCapabilityHeld(route, canWith([])), false);
});

test('composition 未下发（can 恒 false）时门控菜单 fail-closed 隐藏', () => {
  const canNone = () => false;
  assert.equal(routeCapabilityHeld({ capability: 'role.view' }, canNone), false);
  assert.equal(routeCapabilityHeld(routeById.get('nodes')!, canNone), false);
  // 无权限点菜单不受影响。
  assert.equal(routeCapabilityHeld({}, canNone), true);
});

test('WHTEST-722: 插件市场菜单映射 plugin.view / license.view，仅 project.view 的无权限用户看不到', () => {
  assert.deepEqual(routeById.get('plugin-market')!.capability, ['plugin.view', 'license.view']);
  // 仅有 project.view（无插件市场权限）的用户看不到插件市场菜单。
  assert.equal(held('plugin-market', READONLY_CAPS), false);
  // 持有 plugin.view 或 license.view 之一即可见。
  assert.equal(held('plugin-market', ['plugin.view']), true);
  assert.equal(held('plugin-market', ['license.view']), true);
});

test('WHTEST-1076: 仅 project.view 的只读用户不展示智能中心 / 系统管理越权菜单', () => {
  // 智能中心各组按各资源的 view 点声明，只读用户不持有这些点，必须看不到这些菜单（缺陷主场景）。
  // （API 密钥 / MCP 服务器 / 工具默认权限已于 2026-12-23 改为登录即可，不在此列。）
  for (const id of AI_CENTER_IDS) {
    assert.equal(held(id, READONLY_CAPS), false, id + ' 不应对仅 project.view 用户展示');
  }
  // 系统管理各组（存储 / 环境依赖 / 操作日志）同样对只读用户隐藏。
  for (const id of [...SYSTEM_IDS, 'security-oplogs']) {
    assert.equal(held(id, READONLY_CAPS), false, id + ' 不应对仅 project.view 用户展示');
  }
  // 项目管理（project.view 本职）与个人偏好（仪表盘 / 外观 / 对话形象 / API 密钥 / MCP 服务器 /
  // 工具默认权限）保留。
  for (const id of [
    'projects',
    'dashboard',
    'settings-appearance',
    'settings-quickchat',
    'settings-apikeys',
    'settings-mcp-server',
    'settings-approvals',
  ]) {
    assert.equal(held(id, READONLY_CAPS), true, id + ' 应对只读用户保留');
  }
  // 治理 / 通知 / 节点等管理菜单对只读用户隐藏（WHTEST-727 不回归：project.view 不蕴含任何模块的 view 点）。
  for (const id of ['settings-users', 'settings-orgs', 'settings-roles', 'notifications', 'nodes']) {
    assert.equal(held(id, READONLY_CAPS), false, id + ' 不应对只读用户展示');
  }
});

test('WHTEST-1076: 智能中心 / 系统管理菜单对相应资源的 view 持有者可见', () => {
  assert.equal(held('settings-models', ['ai.model.view']), true);
  assert.equal(held('settings-mcp', ['ai.mcp.view']), true);
  assert.equal(held('settings-skills', ['ai.skill.view']), true);
  assert.equal(held('settings-sops', ['sop.view']), true);
  // 系统管理：system.config.view / edit 持有者可见存储 / 环境依赖 / 版本更新。
  for (const id of SYSTEM_IDS) {
    assert.equal(held(id, ['system.config.view']), true);
    assert.equal(held(id, ['system.config.edit']), true);
  }
  // 旧的完整模块级持有者（如 plugin.manage）在服务端已换算出全部操作级点，智能中心 / 系统管理照旧全可见。
  // 模型请求（security-llmlogs）除外：llmlog.read 是独立权限点（与操作日志互不包含），不在智能中心管理类点里。
  const fullManagerMenuIds = AI_CENTER_IDS.filter((id) => id !== 'security-llmlogs');
  const fullManagerCaps = [
    'plugin.view',
    'plugin.install',
    'plugin.edit',
    'plugin.delete',
    'ai.model.view',
    'ai.mcp.view',
    'ai.skill.view',
    'sop.view',
    'llmlog.read',
    'system.config.view',
    'system.config.edit',
  ];
  for (const id of [...fullManagerMenuIds, ...SYSTEM_IDS]) {
    assert.equal(held(id, fullManagerCaps), true, id + ' 应对完整的管理类持有者可见');
  }
});

test('WHTEST-727: 智能中心菜单只认本资源的 view 点（或语义不回归）', () => {
  assert.equal(held('settings-models', ['ai.model.view']), true);
  assert.equal(held('settings-mcp', ['ai.mcp.view']), true);
  assert.equal(held('settings-skills', ['ai.skill.view']), true);
  assert.equal(held('settings-sops', ['sop.view']), true);
  // 别的资源的 view 点不点亮本菜单；无任何相关能力位则隐藏。
  assert.equal(held('settings-models', ['ai.mcp.view']), false);
  assert.equal(held('settings-sops', ['ai.model.view']), false);
  assert.equal(held('settings-models', ['node.exec']), false);
});

test('WHTEST-727: 模块 view 只读用户保留对应治理 / 通知 / 节点 / 环境依赖菜单', () => {
  assert.equal(held('settings-users', ['user.view']), true);
  assert.equal(held('settings-orgs', ['org.view']), true);
  assert.equal(held('settings-roles', ['role.view']), true);
  assert.equal(held('notifications', ['notification.view']), true);
  assert.equal(held('nodes', ['node.view']), true);
  assert.equal(held('settings-runtime', ['system.config.view']), true);
  // 管理类动作在服务端已蕴含同资源 view；路由表里显式列出的动作点同样可见。
  assert.equal(held('notifications', ['notification.edit']), true);
  for (const point of ['node.create', 'node.edit', 'node.delete', 'node.exec']) {
    assert.equal(held('nodes', [point]), true, point + ' 持有者应能看节点列表');
  }
  assert.equal(held('settings-runtime', ['system.config.edit']), true);
});

test('WHTEST-727 / WHTEST-730: 治理菜单按模块收窄——view 点只开本模块，任一治理写动作三页都可读', () => {
  // 仅 user.view 可读成员列表，但读不了组织 / 角色（服务端 _USERS_READ_POINTS 等按模块收窄）。
  assert.equal(held('settings-users', ['user.view']), true);
  assert.equal(held('settings-orgs', ['user.view']), false);
  assert.equal(held('settings-roles', ['user.view']), false);
  assert.equal(held('settings-orgs', ['org.view']), true);
  assert.equal(held('settings-users', ['org.view']), false);
  assert.equal(held('settings-roles', ['role.view']), true);
  assert.equal(held('settings-users', ['role.view']), false);
  // 任一治理资源的写动作跨模块可读，三个菜单都可见（与服务端 _GOVERNANCE_WRITE_POINTS 同口径）。
  assert.deepEqual([...GOVERNANCE_WRITE_POINTS], [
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
  ]);
  for (const write of GOVERNANCE_WRITE_POINTS) {
    for (const id of ['settings-users', 'settings-orgs', 'settings-roles']) {
      assert.equal(held(id, [write]), true, id + ' 应对 ' + write + ' 持有者展示');
    }
  }
});

test('过渡别名不写进路由表：别名只在完整持有时才由服务端双发，菜单只认操作级点', () => {
  const aliases = [
    'project.write',
    'user.manage',
    'org.manage',
    'role.manage',
    'ai.model.manage',
    'ai.mcp.manage',
    'ai.skill.manage',
    'plugin.manage',
    'license.manage',
    'notification.manage',
    'node.manage',
    'sso.manage',
    'system.config.manage',
  ];
  for (const alias of aliases) {
    assert.equal(GOVERNANCE_WRITE_POINTS.includes(alias), false);
    for (const route of ROUTES) {
      const points = typeof route.capability === 'string' ? [route.capability] : (route.capability ?? []);
      assert.equal(points.includes(alias), false, route.id + ' 的能力位不应含过渡别名 ' + alias);
    }
  }
});

test('各平台菜单逐一映射到对应能力位（对齐页面只读接口权限）', () => {
  const expected: Record<string, string | readonly string[]> = {
    projects: 'project.view',
    'plugin-market': ['plugin.view', 'license.view'],
    notifications: ['notification.view', 'notification.edit'],
    nodes: ['node.view', 'node.create', 'node.edit', 'node.delete', 'node.exec'],
    'settings-users': ['user.view', ...GOVERNANCE_WRITE_POINTS],
    'settings-orgs': ['org.view', ...GOVERNANCE_WRITE_POINTS],
    'settings-roles': ['role.view', ...GOVERNANCE_WRITE_POINTS],
    'settings-models': 'ai.model.view',
    'settings-mcp': 'ai.mcp.view',
    'settings-skills': 'ai.skill.view',
    'settings-sops': 'sop.view',
    'settings-storage': ['system.config.view', 'system.config.edit'],
    'settings-runtime': ['system.config.view', 'system.config.edit'],
    'security-oplogs': 'oplog.read',
    'security-llmlogs': 'llmlog.read',
  };
  for (const [id, capability] of Object.entries(expected)) {
    const route = routeById.get(id);
    assert.ok(route, 'ROUTES 里应有 ' + id);
    assert.deepEqual(route.capability, capability, id + ' 的能力位映射不符');
  }
  // 操作日志与模型请求日志权限点完全独立，互不包含。
  assert.equal(held('security-llmlogs', ['oplog.read']), false);
  assert.equal(held('security-llmlogs', ['llmlog.read']), true);
  assert.equal(held('security-oplogs', ['llmlog.read']), false);
  // API 密钥 / MCP 服务器 / 工具默认权限已收进账号设置弹窗（hidden 只挡侧栏），
  // 2026-12-23 起登录即可、不再声明 capability。
  for (const id of ['settings-apikeys', 'settings-mcp-server', 'settings-approvals']) {
    const route = routeById.get(id);
    assert.ok(route, 'ROUTES 里应有 ' + id);
    assert.equal(route.hidden, true, id + ' 仍是隐藏深链落点');
    assert.equal(route.capability, undefined, id + ' 不再声明 capability（登录即可）');
  }
});

test('无只读权限点的个人偏好菜单与深链路由不声明 capability（仪表盘 / 外观 / 对话形象 / API 密钥 / MCP 服务器 / 工具默认权限 / 对话 / OAuth 授权 / 登录）', () => {
  for (const id of [
    'dashboard',
    'settings-appearance',
    'settings-quickchat',
    'settings-apikeys',
    'settings-mcp-server',
    'settings-approvals',
    'langgraph-chat',
    'oauth-authorize',
    'login',
  ]) {
    const route = routeById.get(id);
    assert.ok(route, 'ROUTES 里应有 ' + id);
    assert.equal(route.capability, undefined, id + ' 不应声明 capability');
    assert.equal(routeCapabilityHeld(route, canWith([])), true);
  }
});

test('AppShell.isVisible 统一叠加能力位门控（接线不回归）', () => {
  assert.match(shellSrc, /routeCapabilityHeld\(route, can\)/);
  assert.match(shellSrc, /import[\s\S]*?routeCapabilityHeld[\s\S]*?from ["']\.\.\/routes["']/);
});
