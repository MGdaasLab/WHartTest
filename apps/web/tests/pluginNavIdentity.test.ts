/**
 * WHTEST-694：安装好的插件在菜单栏展示的图标和名称错误。
 *
 * 根因：默认 placement（group + groupKey=plugins）的插件落入通用「插件」兜底分组，
 * 图标栏渲染的是分组图标（package）与分组短标（「插件」），与「插件市场」同图标同名；
 * 单条目分组不渲染子菜单、点击直达，插件自身的图标（如 voice-input 的 mic）与名称无处展示。
 * 且 NavIcon 缺少插件声明的 mic 字形，即便取到也会回落默认圆点。
 *
 * 这里把 AppShell 的 mergePluginEntriesIntoGroups 原样抽出（strip 类型后实例化），
 * 用真实的 i18n / slug 叶子函数驱动，回归「单插件以自身图标与名称展示、多插件保持通用分组」。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { groupLabel, groupShortLabel, routeLabel } from '../src/host/i18n.ts';
import { resolvePluginNavItemKey } from '../src/host/projectPluginSlugs.ts';
import type { PluginNavEntry } from '../src/host/projectPluginSlugs.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

const shellSrc = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
const start = shellSrc.indexOf('function mergePluginEntriesIntoGroups(');
const end = shellSrc.indexOf('function SidebarToggleIcon(');
assert.ok(start >= 0 && end > start, 'AppShell.tsx 里找不到 mergePluginEntriesIntoGroups');
const mergeFnSource = stripTypeScriptTypes(shellSrc.slice(start, end));

interface ShellNavItem {
  id: string;
  path: string;
  label: string;
  icon: string;
  pluginId?: string;
}
interface ShellNavGroup {
  key: string;
  label: string;
  shortLabel: string;
  icon: string;
  items: ShellNavItem[];
}

const merge = new Function(
  'ROUTE_BY_PATH',
  'routeLabel',
  'resolvePluginNavItemKey',
  'groupLabel',
  'groupShortLabel',
  'PLUGIN_NAV_GROUP_LABEL',
  'PLUGIN_GROUP_KEY',
  'PROJECT_PLUGIN_GROUP_KEY',
  `${mergeFnSource}\nreturn mergePluginEntriesIntoGroups;`,
)(
  {},
  routeLabel,
  resolvePluginNavItemKey,
  groupLabel,
  groupShortLabel,
  '插件',
  'plugins',
  'project-plugins',
) as (
  baseGroups: ShellNavGroup[],
  entries: PluginNavEntry[],
  layer: 'platform' | 'project',
  language: 'zh' | 'en',
) => ShellNavGroup[];

function entry(overrides: Partial<PluginNavEntry> & { pluginId: string }): PluginNavEntry {
  const page = overrides.page ?? `${overrides.pluginId}.page`;
  return {
    id: page,
    label: '语音输入',
    path: '/voice-input',
    pluginId: overrides.pluginId,
    page,
    contract: 'page.route@1',
    order: 20,
    scope: 'platform',
    placement: { scope: 'platform', mode: 'group', groupKey: 'plugins' },
    ...overrides,
  };
}

test('WHTEST-694: 单个默认分组插件在图标栏以自身图标与名称展示，不再与插件市场同图标同名', () => {
  const groups = merge([], [entry({ pluginId: 'com.wharttest.voice-input', placement: { scope: 'platform', mode: 'group', groupKey: 'plugins', icon: 'mic' } })], 'platform', 'zh');
  const pluginGroup = groups.find((g) => g.key === 'plugins');
  assert.ok(pluginGroup, '默认分组插件仍归入 plugins 分组（排序记忆 key 不变）');
  assert.equal(pluginGroup.label, '语音输入');
  assert.equal(pluginGroup.icon, 'mic');
  assert.equal(pluginGroup.shortLabel, '语音');
  assert.equal(pluginGroup.items.length, 1);
  assert.equal(pluginGroup.items[0].icon, 'mic');
  assert.equal(pluginGroup.items[0].label, '语音输入');
});

test('WHTEST-694: 未声明图标的单插件回落通用插件图标 package，不拿 page id 当图标 id', () => {
  const groups = merge([], [entry({ pluginId: 'com.acme.plain' })], 'platform', 'zh');
  const pluginGroup = groups.find((g) => g.key === 'plugins');
  assert.ok(pluginGroup);
  assert.equal(pluginGroup.items[0].icon, 'package');
  assert.equal(pluginGroup.icon, 'package');
  assert.equal(pluginGroup.label, '语音输入');
});

test('WHTEST-694: 多个插件仍用通用「插件」分组（中/英），条目保留各自图标', () => {
  const entries = [
    entry({ pluginId: 'com.wharttest.voice-input', placement: { scope: 'platform', mode: 'group', groupKey: 'plugins', icon: 'mic' } }),
    entry({ pluginId: 'com.acme.other', label: 'Other Tool', page: 'com.acme.other.page', path: '/other' }),
  ];
  const zh = merge([], entries, 'platform', 'zh').find((g) => g.key === 'plugins');
  assert.ok(zh);
  assert.equal(zh.label, '插件');
  assert.equal(zh.shortLabel, '插件');
  assert.equal(zh.icon, 'package');
  assert.equal(zh.items.length, 2);
  assert.equal(zh.items[0].icon, 'mic');
  assert.equal(zh.items[1].icon, 'package');
  const en = merge([], entries, 'platform', 'en').find((g) => g.key === 'plugins');
  assert.ok(en);
  assert.equal(en.label, 'Plugins');
});

test('WHTEST-694: 项目层单插件兜底分组同样以自身图标与名称展示', () => {
  const groups = merge(
    [],
    [entry({ pluginId: 'com.acme.case-hub', scope: 'project', slug: 'case-hub', path: '/projects/p1/p/case-hub', label: '用例管理', placement: { scope: 'project', mode: 'group', groupKey: 'project-plugins', icon: 'mic' } })],
    'project',
    'zh',
  );
  const pluginGroup = groups.find((g) => g.key === 'project-plugins');
  assert.ok(pluginGroup);
  assert.equal(pluginGroup.label, '用例管理');
  assert.equal(pluginGroup.icon, 'project-mic');
  assert.equal(pluginGroup.shortLabel, '用例');
});

test('项目层语音插件导航换用线性字形，平台层 mic 字形不变', () => {
  const shellSrc = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.match(shellSrc, /icon: group\.icon === "mic" \? "project-mic" : group\.icon/);
  assert.match(shellSrc, /icon: item\.icon === "mic" \? "project-mic" : item\.icon/);
  const navIconSrc = fs.readFileSync(path.join(webSrc, 'host/NavIcon.tsx'), 'utf8');
  assert.match(navIconSrc, /'project-mic':\s*IconMicrophone,/);
  assert.match(navIconSrc, /\bmic:\s*IconMicrophoneFilled,/);
});

test('项目层「项目配置」分组换用线性字形，平台层 sliders 字形不变', () => {
  const projectRoutesSrc = fs.readFileSync(path.join(webSrc, 'projectRoutes.ts'), 'utf8');
  const groupBlock = projectRoutesSrc.match(/key: 'project-config'[\s\S]*?icon: '([^']+)',/);
  assert.equal(groupBlock?.[1], 'project-config');
  const navIconSrc = fs.readFileSync(path.join(webSrc, 'host/NavIcon.tsx'), 'utf8');
  assert.match(navIconSrc, /'project-config':\s*IconAdjustments,/);
  assert.match(navIconSrc, /\bsliders:\s*IconAdjustmentsFilled,/);
});

test('WHTEST-694: standalone 插件分组行为不变（自身名称/图标，缺省 package）', () => {
  const groups = merge([], [entry({ pluginId: 'com.acme.solo', label: 'Solo', placement: { scope: 'platform', mode: 'standalone', groupKey: '' } })], 'platform', 'zh');
  const solo = groups.find((g) => g.key === 'plugin:com.acme.solo');
  assert.ok(solo);
  assert.equal(solo.label, 'Solo');
  assert.equal(solo.icon, 'package');
  assert.equal(solo.items[0].icon, 'package');
});

test('WHTEST-694: NavIcon 备有插件声明的 mic 字形（官方 Tabler filled 面型，D25），不再回落默认圆点', () => {
  const navIconSrc = fs.readFileSync(path.join(webSrc, 'host/NavIcon.tsx'), 'utf8');
  const micBlock = navIconSrc.match(/\bmic:\s*(\w+),/);
  assert.ok(micBlock, 'NavIcon 缺少 mic 字形');
  // 一级导航类目图标统一 Tabler filled 面型（2026-12-04 用户确认，2026-12-08 D25 裁决）：
  // 映射官方 @tabler/icons-react 的 IconMicrophoneFilled（24×24 面型填充）。
  assert.equal(micBlock[1], 'IconMicrophoneFilled');
  // 回落逻辑保持不变：未知 id 仍走 __default。
  assert.match(navIconSrc, /ICONS\[id\] \?\? ICONS\.__default/);
});

test('NavIcon 备有预置测试插件声明的 list-checks（面型）、plug 与 monitor（线性）字形（官方 Tabler 图标），不再回落默认圆点', () => {
  const navIconSrc = fs.readFileSync(path.join(webSrc, 'host/NavIcon.tsx'), 'utf8');
  // D25：list-checks 用官方 Tabler filled 字形，随一级导航迁移面型；plug/monitor 官方无面型字形，保留线性描边（登记豁免）。
  const glyphs: Array<[string, RegExp, string]> = [
    ['list-checks', /'list-checks':\s*(\w+),/, 'IconListCheckFilled'],
    ['plug', /\bplug:\s*(\w+),/, 'IconPlug'],
    ['monitor', /\bmonitor:\s*(\w+),/, 'IconDeviceDesktop'],
  ];
  for (const [id, pattern, expected] of glyphs) {
    const block = pattern.exec(navIconSrc);
    assert.ok(block, `NavIcon 缺少 ${id} 字形`);
    assert.equal(block[1], expected, `${id} 应映射官方 Tabler 图标 ${expected}`);
  }
  // 24×24 viewBox、stroke=currentColor 等公共属性由官方组件内建；回落逻辑没变：未知 id 仍走 __default。
  assert.match(navIconSrc, /ICONS\[id\] \?\? ICONS\.__default/);
});
