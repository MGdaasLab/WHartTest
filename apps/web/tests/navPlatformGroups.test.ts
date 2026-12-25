/**
 * 平台层导航入口搬家回归（路由全部不变，右列高亮 / 展开与命令面板由分组条目通用驱动）：
 * - 「通知」并入「系统管理」子菜单（首条）：一级图标栏不再有独立的 notifications 分组；
 * - 系统管理子菜单内的展示型小节「运维管理」收纳 存储与数据 / 环境依赖 / 操作日志：
 *   不新增一级分组、不注册一级图标、不参与顺序记忆 / 高亮 / 命令面板（NavGroup.sections 纯展示）；
 * - 「API 密钥」从「用户管理」子菜单、「工具默认权限」从「智能中心」子菜单搬进右上角账户菜单（路由 hidden 只挡侧栏，命令面板收进账户组）；
 * - 「用户管理」一级分组整体并入「系统管理」，子菜单按 用户与权限 → 运维管理 两个展示型小节收纳（小节名可一键改），一级图标栏六组；
 * - 个人的「外观与语言」「对话形象」不再是页面：搬进头像菜单的「账号设置」弹窗，两条旧地址保留为深链落点（hidden）。
 * navOrder 记忆由 normalizeOrder 按默认顺序补位 / 忽略下线键，新结构自然生效。
 *
 * routes.ts / AppShell.tsx 依赖 React 无法在 node 里直接 import，按 navCapabilityGate.test.ts 的做法读源码抽出或做源码断言。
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
const userMenuSrc = fs.readFileSync(path.join(webSrc, 'host/UserMenu.tsx'), 'utf8');
const i18nSrc = fs.readFileSync(path.join(webSrc, 'host/i18n.ts'), 'utf8');

function extractArrayLiteral(name, endMarker, transform) {
  const start = routesSrc.indexOf(`export const ${name} = [`);
  const end = routesSrc.indexOf(endMarker);
  assert.ok(start >= 0 && end > start, `routes.ts 里找不到 ${name} 表`);
  const body = transform
    ? transform(routesSrc.slice(start + `export const ${name} = `.length, end + endMarker.length))
    : routesSrc.slice(start + `export const ${name} = `.length, end + endMarker.length);
  // ROUTES 展开引用了治理写动作常量，本用例只读路由元数据，传空数组顶替即可。
  return new Function('GOVERNANCE_WRITE_POINTS', 'return ' + stripTypeScriptTypes(body) + ';')([]);
}

const GROUPS = extractArrayLiteral(
  'PLATFORM_NAV_GROUPS',
  '] as const satisfies readonly ConstNavGroup[];',
);
const ROUTES = extractArrayLiteral(
  'ROUTES',
  '] as const satisfies readonly AppRoute[];',
  (literal) => literal.replace(/component: [A-Za-z0-9_]+/g, 'component: null'),
);

test('一级图标栏六组：通知 / 运维管理 / 用户管理都不再有独立分组，系统图标不变', () => {
  const keys = GROUPS.map((group) => group.key);
  assert.deepEqual(keys, [
    'dashboard',
    'workspace',
    'ai',
    'plugin-market',
    'nodes',
    'system',
  ]);
  const system = GROUPS.find((group) => group.key === 'system');
  assert.ok(system, 'PLATFORM_NAV_GROUPS 里应有 system 分组');
  assert.equal(system.label, '系统管理');
  assert.equal(system.icon, 'sliders');
});

test('系统管理子菜单 = 通知管理 + 用户与权限 / 运维管理 两个小节共七条（个人设置不在侧栏）', () => {
  const byKey = new Map(GROUPS.map((group) => [group.key, group]));
  const system = byKey.get('system');
  assert.deepEqual(system.items, [
    'notifications',
    'settings-users',
    'settings-orgs',
    'settings-roles',
    'settings-storage',
    'settings-runtime',
    'security-oplogs',
  ]);
  // 通知管理是平台级的通道 / 策略 / 发送记录：留在系统管理、不归任何小节；「个人设置」小节随个人设置搬家一起下线。
  assert.deepEqual(system.sections, [
    { label: '用户与权限', items: ['settings-users', 'settings-orgs', 'settings-roles'] },
    { label: '运维管理', items: ['settings-storage', 'settings-runtime', 'security-oplogs'] },
  ], '系统管理子菜单应含 用户与权限 / 运维管理 两个展示型小节');
  const sectionItems = system.sections.flatMap((section) => section.items);
  for (const id of sectionItems) {
    assert.ok(system.items.includes(id), `小节条目 ${id} 必须在所在分组 items 内`);
  }
  assert.equal(byKey.get('permissions'), undefined, '「用户管理」一级分组不应再存在');
  for (const group of GROUPS) {
    assert.equal(group.items.includes('settings-apikeys'), false, 'API 密钥不应再出现在任何侧栏分组');
    assert.equal(group.items.includes('settings-approvals'), false, '工具默认权限不应再出现在任何侧栏分组');
    // 外观与语言 / 对话形象是个人设置：搬进头像菜单的「账号设置」弹窗，不占侧栏菜单位。
    assert.equal(group.items.includes('settings-appearance'), false, '外观与语言不应再出现在任何侧栏分组');
    assert.equal(group.items.includes('settings-quickchat'), false, '对话形象不应再出现在任何侧栏分组');
  }
  const ai = byKey.get('ai');
  assert.deepEqual(ai.items, [
    'settings-models',
    'security-llmlogs',
    'settings-mcp',
    'settings-skills',
    'settings-sops',
  ], '智能中心子菜单去掉工具默认权限后保留五项');
});

test('路由本体不变：通知 / 存储 / 环境依赖 / 操作日志照旧，账户资源页都是账号设置的深链落点（hidden）', () => {
  const expected = {
    notifications: { label: '通知管理', path: '/notifications', contract: 'services.notifications@1' },
    'settings-storage': { label: '存储与数据', path: '/settings/storage', contract: 'settings.storage@1' },
    'settings-runtime': { label: '环境依赖', path: '/settings/runtime', contract: 'settings.runtime@1' },
    'security-oplogs': { label: '操作日志', path: '/security/oplogs', contract: 'security.oplogs@1' },
  };
  for (const [id, meta] of Object.entries(expected)) {
    const route = ROUTES.find((candidate) => candidate.id === id);
    assert.ok(route, `ROUTES 里应保留 ${id} 路由`);
    assert.deepEqual({ label: route.label, path: route.path, contract: route.contract }, meta, `${id} 路由本体不应变`);
    assert.notEqual(route.hidden, true, `${id} 应继续出现在命令面板与右列高亮`);
  }
  const apiKeys = ROUTES.find((candidate) => candidate.id === 'settings-apikeys');
  assert.ok(apiKeys, 'ROUTES 里应保留 settings-apikeys 路由');
  assert.equal(apiKeys.label, 'API 密钥');
  assert.equal(apiKeys.path, '/settings/apikeys');
  assert.equal(apiKeys.contract, 'settings.apikeys@1');
  assert.equal(apiKeys.capability, undefined, 'API 密钥登录即可（2026-12-23 起，不设能力位）');
  assert.equal(apiKeys.hidden, true, 'hidden 只挡侧栏 / 分组渲染，深链与账户菜单仍可达');
  const approvals = ROUTES.find((candidate) => candidate.id === 'settings-approvals');
  assert.ok(approvals, 'ROUTES 里应保留 settings-approvals 路由');
  assert.equal(approvals.label, '工具默认权限');
  assert.equal(approvals.path, '/settings/approvals');
  assert.equal(approvals.contract, 'settings.approvals@1');
  assert.equal(approvals.capability, undefined, '工具默认权限登录即可（2026-12-23 起，不设能力位）');
  assert.equal(approvals.hidden, true, 'hidden 只挡侧栏 / 分组渲染，深链与命令面板仍可达');
  // API 密钥 / MCP 服务器 / 工具默认权限与外观 / 对话形象一样是账号设置的深链落点：
  // 命中即停在进来前那一页并打开弹窗的对应分区（组件见 PersonalSettingsEntry），页面本体只在弹窗里渲染。
  for (const [id, entry] of Object.entries({
    'settings-apikeys': 'ApiKeyEntry',
    'settings-mcp-server': 'McpServerEntry',
    'settings-approvals': 'ApprovalsEntry',
    'settings-appearance': 'AppearanceEntry',
    'settings-quickchat': 'QuickChatEntry',
  })) {
    const route = ROUTES.find((candidate) => candidate.id === id);
    assert.ok(route, `ROUTES 里应保留 ${id} 深链落点`);
    assert.match(routesSrc, new RegExp(`component: ${entry},`), `${id} 的组件是 ${entry}（不再渲染独立页面）`);
  }
  // 外观与语言 / 对话形象：地址与页面契约保留（通知深链、书签仍可用），但不再是独立页面——
  // hidden 深链落点，命中即停在原来那一页并打开「账号设置」弹窗的对应分区；登录即可，不声明 capability。
  for (const [id, meta] of Object.entries({
    'settings-appearance': { label: '外观与语言', path: '/settings/appearance', contract: 'settings.appearance@1' },
    'settings-quickchat': { label: '对话形象', path: '/settings/quickchat', contract: 'settings.quickchat@1' },
  })) {
    const route = ROUTES.find((candidate) => candidate.id === id);
    assert.ok(route, `ROUTES 里应保留 ${id} 深链落点`);
    assert.deepEqual({ label: route.label, path: route.path, contract: route.contract }, meta);
    assert.equal(route.capability, undefined, `${id} 是个人设置，不设能力位`);
    assert.equal(route.hidden, true, `${id} 不占侧栏菜单位`);
  }
});

test('账户菜单只有一个「账号设置」入口（齿轮图标），API 密钥 / MCP 服务器 / 工具默认权限都收进账号设置弹窗', () => {
  // 「账号设置」是账户菜单里唯一的账户类条目：打开居中的账号设置弹窗，登录即可、不按能力位显隐。
  assert.match(userMenuSrc, /accountSettings: string;/, 'UserMenuCopy 需要成对的 accountSettings 文案字段');
  assert.match(userMenuSrc, /<GearIcon \/>/, '账号设置条目用齿轮图标');
  assert.match(userMenuSrc, /\{copy\.accountSettings\}/);
  assert.match(userMenuSrc, /data-nav="account-settings"/, '账号设置条目保留 data-nav 供指引 / 测试定位');
  assert.match(userMenuSrc, /closeMenu\(true\);\s*onOpenAccountSettings\(\);/, '点「账号设置」先把焦点还给头像再打开弹窗');
  // 个人资料 / API 密钥 / MCP 服务器 / 工具默认权限条目连同 href 下发与跳转接线全部下线。
  for (const gone of [
    'apiKeysHref',
    'mcpServerHref',
    'approvalsHref',
    'onOpenProfile',
    'onNavigateApiKeys',
    'onNavigateMcpServer',
    'onNavigateApprovals',
    'copy.userProfile',
    'copy.apiKeys',
    'copy.mcpServer',
    'copy.approvals',
    '<ProfileIcon />',
    '<KeyIcon />',
    '<ServerIcon />',
    '<ShieldCheckIcon />',
    '<SlidersIcon />',
  ]) {
    assert.equal(userMenuSrc.includes(gone), false, `账户菜单不应再有 ${gone}`);
  }
  assert.match(shellSrc, /onOpenAccountSettings=\{\(\) => requestPersonalSettings\("appearance"\)\}/, 'AppShell 经请求通道打开账号设置');
  assert.doesNotMatch(shellSrc, /apiKeysHref=|mcpServerHref=|approvalsHref=/, '壳层不再给账户菜单下发页面 href');
  // 命令面板账户组保留资源三分区条目：指向深链落点，选了就停在当前页并打开弹窗的对应分区
  // （2026-12-23 起登录即可，不再按 canView* 能力位门控）。
  assert.match(shellSrc, /layer === "platform" && mcpServerRoute\) \{\s*paletteItems\.push/, '命令面板保留 MCP 服务器条目');
  assert.match(shellSrc, /layer === "platform" && apiKeysRoute\) \{\s*paletteItems\.push/, '命令面板保留 API 密钥条目');
  assert.match(shellSrc, /layer === "platform" && approvalsRoute\) \{\s*paletteItems\.push/, '命令面板保留工具默认权限条目');
  assert.match(shellSrc, /groupKey: "account"/, '命令面板归入账户组');
  assert.match(i18nSrc, /accountSettings: '账号设置'/);
  assert.match(i18nSrc, /accountSettings: 'Account settings'/);
  // 修改密码命令也打开账号设置弹窗的「修改密码」分区（原独立密码弹窗已收编下线）。
  assert.match(shellSrc, /onChangePassword=\{\(\) => requestPersonalSettings\("password"\)\}/);
  // 命令面板账户组保留外观与语言 / 对话形象两条（指向深链落点：选了就打开账号设置弹窗的对应分区）。
  assert.match(
    shellSrc,
    /for \(const personalRoute of \[ROUTE_BY_ID\["settings-appearance"\], ROUTE_BY_ID\["settings-quickchat"\]\]\) \{[\s\S]*?paletteItems\.push\(\{[\s\S]*?groupKey: "account"/,
    '命令面板账户组应保留外观与语言与对话形象条目',
  );
});

test('「运维管理」小节是纯展示父级：系统管理子菜单渲染小节标题与小节条目缩进', () => {
  assert.match(shellSrc, /sectionTitleByItem/, 'AppShell 按 sections 计算小节标题落点');
  assert.match(shellSrc, /className="subnav-section-title"/, '小节标题独立样式（不可点击的 div）');
  assert.match(shellSrc, /indentedItemIds\.has\(item\.id\) \? " is-indented"/, '小节条目统一缩进');
  assert.match(shellSrc, /groupLabel\(\s*language,\s*sectionTitleByItem\.get\(item\.id\)/, '小节标题按 i18n 键解析（zh 原文 / en Ops Management）');
  assert.match(i18nSrc, /运维管理: 'Ops Management'/, '小节标题 zh / en 成对');
  assert.match(i18nSrc, /用户与权限: 'Users & Permissions'/);
  // 「个人设置」小节已随个人设置搬进头像菜单的「账号设置」而下线，英文表里不再留这一键。
  assert.doesNotMatch(i18nSrc, /个人设置: 'Personal'/);
});
