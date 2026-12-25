/**
 * 语音输入菜单入口归组回归：一级图标栏不再有独立语音图标，「智能中心」子菜单末位出现「语音输入」。
 *
 * 机制（清单驱动，前端只装配）：
 * - 插件清单 client.placement.groupKey: plugins → ai（bundled-plugins/voice-input/wharttest.plugin.yaml）；
 *   服务端 derive_manifest_nav_placement 每次现算默认 placement（管理员覆盖仍优先），
 *   composition 给 nav.item 槽位条目盖 data.placement，前端 mergePluginEntriesIntoGroups 按 groupKey
 *   把条目并入已有 ai 分组 items 末尾（既有五项之后），不再产生独立 / plugins 兜底分组；
 * - 页面路由与深链不变：nav.item 与 page.route 槽位 path 均保持 /voice-input；
 * - wharttest.navOrder 兼容：normalizeOrder 对缺失条目按默认顺序补位——语音输入在 ai 分组默认顺序里
 *   排在最后，未自定义账号与已自定义账号（存了 ai 分组旧顺序）都会自然落到末位。
 *
 * AppShell.tsx 依赖 React 无法在 node 里直接 import，按 pluginNavIdentity.test.ts 的做法读源码抽出 merge 函数。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { groupLabel, groupShortLabel, routeLabel } from '../src/host/i18n.ts';
import { readNavItemOrder } from '../src/host/navLayout.ts';
import { resolvePluginNavItemKey } from '../src/host/projectPluginSlugs.ts';
import type { PluginNavEntry } from '../src/host/projectPluginSlugs.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const repoRoot = path.resolve(__dirname, '../../..');

const VOICE_PAGE_ID = 'com.wharttest.voice-input.page';
/** 与 routes.ts 的 ai 分组五项一致（工具默认权限已搬进账户菜单）；顺序即 PLATFORM_NAV_GROUPS 里的字面量顺序。 */
const AI_STATIC_ITEMS = [
  'settings-models',
  'security-llmlogs',
  'settings-mcp',
  'settings-skills',
  'settings-sops',
] as const;

function voiceEntry(overrides: Partial<PluginNavEntry> = {}): PluginNavEntry {
  return {
    id: VOICE_PAGE_ID,
    label: '语音输入',
    path: '/voice-input',
    pluginId: 'com.wharttest.voice-input',
    page: VOICE_PAGE_ID,
    contract: 'page.route@1',
    order: 20,
    scope: 'platform',
    placement: { scope: 'platform', mode: 'group', groupKey: 'ai', icon: 'mic' },
    ...overrides,
  };
}

interface TestNavGroup {
  key: string;
  label: string;
  shortLabel: string;
  icon: string;
  items: { id: string; path: string; label: string; icon: string }[];
}

/** 按 AppShell staticNavGroups 的构造口径造基座分组（条目只带排序 / 断言需要的字段）。 */
function baseGroups(): TestNavGroup[] {
  const routesSrc = fs.readFileSync(path.join(webSrc, 'routes.ts'), 'utf8');
  const marker = 'export const PLATFORM_NAV_GROUPS = ';
  const start = routesSrc.indexOf(marker);
  const end = routesSrc.indexOf("] as const satisfies readonly ConstNavGroup[];");
  assert.ok(start >= 0 && end > start, 'routes.ts 里找不到 PLATFORM_NAV_GROUPS 表');
  const literal = stripTypeScriptTypes(
    routesSrc.slice(start + marker.length, end + '] as const satisfies readonly ConstNavGroup[];'.length),
  );
  const groups = new Function(`return ${literal};`)() as Array<{
    key: string;
    label: string;
    icon: string;
    items: readonly string[];
  }>;
  return groups.map((group) => ({
    key: group.key,
    label: group.label,
    shortLabel: group.label,
    icon: group.icon,
    items: group.items.map((id) => ({ id, path: `/${id}`, label: id, icon: id })),
  }));
}

const shellSrc = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
const mergeStart = shellSrc.indexOf('function mergePluginEntriesIntoGroups(');
const mergeEnd = shellSrc.indexOf('function SidebarToggleIcon(');
assert.ok(mergeStart >= 0 && mergeEnd > mergeStart, 'AppShell.tsx 里找不到 mergePluginEntriesIntoGroups');
const merge = new Function(
  'ROUTE_BY_PATH',
  'routeLabel',
  'resolvePluginNavItemKey',
  'groupLabel',
  'groupShortLabel',
  'PLUGIN_NAV_GROUP_LABEL',
  'PLUGIN_GROUP_KEY',
  'PROJECT_PLUGIN_GROUP_KEY',
  `${stripTypeScriptTypes(shellSrc.slice(mergeStart, mergeEnd))}\nreturn mergePluginEntriesIntoGroups;`,
)({}, routeLabel, resolvePluginNavItemKey, groupLabel, groupShortLabel, '插件', 'plugins', 'project-plugins') as (
  base: TestNavGroup[],
  entries: PluginNavEntry[],
  layer: 'platform' | 'project',
  language: 'zh' | 'en',
) => TestNavGroup[];

async function withStorage<T>(initial: Record<string, string>, run: () => T | Promise<T>): Promise<T> {
  const table = new Map(Object.entries(initial));
  const storage = {
    getItem: (key: string) => table.get(key) ?? null,
    setItem: (key: string, value: string) => void table.set(key, value),
  };
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  try {
    return await run();
  } finally {
    Reflect.deleteProperty(globalThis, 'localStorage');
  }
}

test('清单：语音输入 client.placement 归入智能中心分组（groupKey ai），层级与模式不变', () => {
  const yaml = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/voice-input/wharttest.plugin.yaml'),
    'utf8',
  );
  const placementBlock = yaml.match(/  placement:\n((?:    .*\n)+?)(?=  apiAllowlist:)/);
  assert.ok(placementBlock, '清单 client.placement 块缺失');
  assert.match(placementBlock[1], /mode: group/);
  assert.match(placementBlock[1], /groupKey: ai\b/);
  assert.doesNotMatch(placementBlock[1], /groupKey: plugins/);
  assert.match(yaml, /  scope: platform/);
});

test('清单：语音页面路由与深链不变（nav.item / page.route 槽位均 /voice-input，图标与名称沿用）', () => {
  const yaml = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/voice-input/wharttest.plugin.yaml'),
    'utf8',
  );
  const navBlock = yaml.match(/    - slot: nav\.item\n((?:      .*\n)+?)(?=    - slot:)/);
  assert.ok(navBlock, '清单 nav.item 槽位缺失');
  assert.match(navBlock[1], /path: \/voice-input/);
  assert.match(navBlock[1], /icon: mic/);
  assert.match(navBlock[1], /label: 语音输入/);
  assert.match(navBlock[1], /permission: plugin\.edit/);
  const pageBlock = yaml.match(/    - slot: page\.route\n((?:      .*\n)+?)(?=    - slot:)/);
  assert.ok(pageBlock, '清单 page.route 槽位缺失');
  assert.match(pageBlock[1], /path: \/voice-input/);
});

test('装配：placement(groupKey ai) 的语音条目并入智能中心子菜单末位，一级栏不再产生独立语音分组', () => {
  const base = baseGroups();
  const groups = merge(base, [voiceEntry()], 'platform', 'zh');
  const ai = groups.find((group) => group.key === 'ai');
  assert.ok(ai, '智能中心分组仍在');
  const ids = ai.items.map((item) => item.id);
  assert.deepEqual(ids.slice(0, AI_STATIC_ITEMS.length), [...AI_STATIC_ITEMS], '既有五项顺序不变');
  assert.equal(ids.length, AI_STATIC_ITEMS.length + 1, '智能中心子菜单只新增语音输入一条');
  assert.equal(ids[ids.length - 1], VOICE_PAGE_ID, '语音输入排在子菜单末位');
  const voice = ai.items[ai.items.length - 1];
  assert.equal(voice.path, '/voice-input');
  assert.equal(voice.icon, 'mic', '子菜单条目沿用 mic 图标');
  assert.equal(voice.label, '语音输入');
  assert.equal(voice.pluginId, 'com.wharttest.voice-input');
  assert.ok(
    !groups.some((group) => group.key === 'plugins'),
    '一级图标栏不再出现通用/独立语音分组（无独立语音图标）',
  );
  assert.ok(
    !groups.some((group) => group.key.startsWith('plugin:')),
    '不产生 standalone 插件分组',
  );
  assert.deepEqual(
    groups.map((group) => group.key),
    base.map((group) => group.key),
    '一级图标栏分组集合与数量不变（语音不再占一位）',
  );
});

test('装配：英文模式下语音条目标签与归组不变（分组英文短标沿用宿主翻译）', () => {
  const groups = merge(baseGroups(), [voiceEntry()], 'platform', 'en');
  const ai = groups.find((group) => group.key === 'ai');
  assert.ok(ai);
  assert.equal(ai.items[ai.items.length - 1].label, '语音输入', '插件未提供 labelEn 时沿用清单中文名');
  assert.ok(!groups.some((group) => group.key === 'plugins'));
});

test('navOrder 兼容：未自定义账号按新默认顺序，语音输入在智能分组末位', async () => {
  await withStorage({}, () => {
    const ids = [...AI_STATIC_ITEMS, VOICE_PAGE_ID];
    const ordered = readNavItemOrder('ai', ids, 'platform');
    assert.deepEqual(ordered, ids);
    assert.equal(ordered[ordered.length - 1], VOICE_PAGE_ID);
  });
});

test('navOrder 兼容：已自定义账号存有智能分组旧顺序时，语音输入仍补位到末位', async () => {
  const customized = [...AI_STATIC_ITEMS].reverse();
  await withStorage({
    'wharttest.navOrder': JSON.stringify({ platformItems: { ai: customized } }),
  }, () => {
    const ids = [...AI_STATIC_ITEMS, VOICE_PAGE_ID];
    const ordered = readNavItemOrder('ai', ids, 'platform');
    assert.deepEqual(ordered.slice(0, AI_STATIC_ITEMS.length), customized, '用户自定义顺序不受影响');
    assert.equal(ordered[ordered.length - 1], VOICE_PAGE_ID, '新条目按默认顺序补位到末位');
  });
});