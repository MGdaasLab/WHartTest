/**
 * 快捷对话抽屉宽度的默认取值与存储键升版（用户裁决：默认宽度随视口缩放，不再打开即最大）。
 *
 * 原「无偏好时取拖拽上限（视口 2/3）」改为「视口 40%，触底最小宽」；
 * 存储键 v3 → v4：v3 里记的都是「打开即最大宽」时代的结果（面板挂载即写回），整体忽略
 * （读到回落点时顺手清掉），让既有用户按新默认重新拿一次宽度，之后再拖以 v4 记。
 *
 * 直接 import QuickChatWidget.layout.ts 过不了 node ESM 的扩展名解析（源码按 bundler 风格
 * 写相对导入）：用 node:module 的 registerHooks 只给本文件进程补「相对导入补 .ts」的 resolve
 * 钩子，再动态加载真模块来测（不复制逻辑、不改测试命令）。node 里没有 window / localStorage：
 * 换上带 innerWidth 与 Map 背书 storage 的假 window 跑，跑完摘掉（与 navLayoutItemOrder.test.ts
 * 同一做法）；取值函数按 typeof window === 'undefined' 兜底 1440 视口，恰好覆盖 SSR / node。
 */
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('.') && !/\.[cm]?[jt]s$/.test(specifier)) {
      return nextResolve(specifier + '.ts', context);
    }
    return nextResolve(specifier, context);
  },
});

const {
  DRAWER_MIN_WIDTH,
  PLUGIN_DRAWER_WIDTH_DELTA,
  QUICK_CHAT_WIDTH_KEY,
  QUICK_CHAT_WIDTH_LEGACY_KEY,
  drawerDefaultWidth,
  drawerMaxWidth,
  drawerOverlayWidth,
  readPluginOverlayWidth,
  readStoredDrawerWidth,
  writeStoredDrawerWidth,
} = await import('../src/host/quickchat/QuickChatWidget.layout.ts');

interface FakeStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

/** Map 背书的 storage：getItem / setItem / removeItem 与 localStorage 同形。 */
function makeStorage(): FakeStorage {
  const map = new Map<string, string>();
  return {
    getItem: (key) => (map.has(key) ? (map.get(key) ?? null) : null),
    setItem: (key, value) => {
      map.set(key, value);
    },
    removeItem: (key) => {
      map.delete(key);
    },
  };
}

function installWindow(innerWidth: number, storage: FakeStorage): void {
  Object.defineProperty(globalThis, 'window', {
    value: { innerWidth, localStorage: storage },
    configurable: true,
    writable: true,
  });
}

function removeWindow(): void {
  Reflect.deleteProperty(globalThis, 'window');
}

test('无存储偏好时默认宽度 = 视口 40%（触底最小宽）：1440 → 576，1920 → 768', () => {
  const storage = makeStorage();
  try {
    installWindow(1440, storage);
    assert.equal(drawerDefaultWidth(), 576);
    assert.equal(readStoredDrawerWidth(), 576);
    installWindow(1920, storage);
    assert.equal(readStoredDrawerWidth(), 768);
    installWindow(1180, storage);
    assert.equal(readStoredDrawerWidth(), DRAWER_MIN_WIDTH);
    // v4 存了非数字垃圾也按无偏好处理
    storage.setItem(QUICK_CHAT_WIDTH_KEY, 'not-a-number');
    assert.equal(readStoredDrawerWidth(), DRAWER_MIN_WIDTH);
  } finally {
    removeWindow();
  }
});

test('旧 v3 键（打开即最大宽时代）被忽略：读不到新默认，且回落时被清掉', () => {
  const storage = makeStorage();
  try {
    storage.setItem(QUICK_CHAT_WIDTH_LEGACY_KEY, '960');
    installWindow(1440, storage);
    assert.equal(readStoredDrawerWidth(), 576);
    assert.equal(storage.getItem(QUICK_CHAT_WIDTH_LEGACY_KEY), null);
  } finally {
    removeWindow();
  }
});

test('拖拽后的偏好以 v4 记：写入生效、原样读回', () => {
  const storage = makeStorage();
  try {
    installWindow(1440, storage);
    writeStoredDrawerWidth(700);
    assert.equal(storage.getItem(QUICK_CHAT_WIDTH_KEY), '700');
    assert.equal(readStoredDrawerWidth(), 700);
  } finally {
    removeWindow();
  }
});

test(`越界值仍被收敛：写入口与读出口都收敛到 [${DRAWER_MIN_WIDTH}, 视口 2/3]`, () => {
  const storage = makeStorage();
  try {
    installWindow(1440, storage);
    writeStoredDrawerWidth(100);
    assert.equal(storage.getItem(QUICK_CHAT_WIDTH_KEY), String(DRAWER_MIN_WIDTH));
    writeStoredDrawerWidth(100000);
    assert.equal(storage.getItem(QUICK_CHAT_WIDTH_KEY), '960');
    // 存储里被塞进越界原值（旧版本写入 / 手工改动）读回也收敛
    storage.setItem(QUICK_CHAT_WIDTH_KEY, '20000');
    assert.equal(readStoredDrawerWidth(), 960);
    storage.setItem(QUICK_CHAT_WIDTH_KEY, '50');
    assert.equal(readStoredDrawerWidth(), DRAWER_MIN_WIDTH);
  } finally {
    removeWindow();
  }
});

test('window / localStorage 缺失（SSR / node 测试环境）按无偏好处理', () => {
  removeWindow();
  assert.equal(readStoredDrawerWidth(), 576);
  assert.equal(drawerDefaultWidth(), 576);
});

test('覆盖插件抽屉时只小幅加宽：宽度跟随插件抽屉，窄屏保持全屏', () => {
  try {
    installWindow(1440, makeStorage());
    assert.equal(drawerOverlayWidth(720), 720 + PLUGIN_DRAWER_WIDTH_DELTA);
    // 覆盖宽度不把对话抽屉推到接近全屏：仍小于拖拽上限（视口 2/3）。
    assert.ok(drawerOverlayWidth(720) < drawerMaxWidth());
    assert.equal(drawerOverlayWidth(1400), 1432);
    // 插件抽屉接近视口时不能超过视口；宽度太小也不低于对话抽屉最小宽。
    installWindow(1000, makeStorage());
    assert.equal(drawerOverlayWidth(990), 1000);
    assert.equal(drawerOverlayWidth(200), DRAWER_MIN_WIDTH);
    // 没拿到插件抽屉宽度时返回 0，让调用方保持自己的普通宽度。
    assert.equal(drawerOverlayWidth(), 0);
    installWindow(500, makeStorage());
    assert.equal(drawerOverlayWidth(480), 500);
  } finally {
    removeWindow();
  }
});

test('读取 PluginIframe 实测宽度：只接受有效正数', () => {
  const installDocument = (width?: string) => {
    Object.defineProperty(globalThis, 'document', {
      value: width === undefined
        ? { querySelector: () => null }
        : { querySelector: () => ({ dataset: { pluginOverlayWidth: width } }) },
      configurable: true,
    });
  };
  try {
    installDocument('736');
    assert.equal(readPluginOverlayWidth(), 736);
    installDocument('72.8');
    assert.equal(readPluginOverlayWidth(), 72.8);
    installDocument('0');
    assert.equal(readPluginOverlayWidth(), 0);
    installDocument('bad');
    assert.equal(readPluginOverlayWidth(), 0);
    installDocument();
    assert.equal(readPluginOverlayWidth(), 0);
    Reflect.deleteProperty(globalThis, 'document');
    assert.equal(readPluginOverlayWidth(), 0);
  } finally {
    Reflect.deleteProperty(globalThis, 'document');
    removeWindow();
  }
});

test('布局接线守卫：插件浮层打开状态由 PluginIframe 标记，快捷对话打开时读取并展开', () => {
  const layout = readFileSync(
    new URL('../src/host/quickchat/QuickChatWidget.layout.ts', import.meta.url),
    'utf8',
  );
  const pluginIframe = readFileSync(
    new URL('../src/host/PluginIframe.tsx', import.meta.url),
    'utf8',
  );
  assert.match(pluginIframe, /hostOverlayWidth/);
  assert.match(pluginIframe, /data-plugin-overlay-width=\{hostOverlayWidth > 0 \? String\(hostOverlayWidth\) : undefined\}/);
  assert.match(layout, /readPluginOverlayWidth\(\)/);
  assert.match(layout, /drawerOverlayWidth\(pluginOverlayWidth\)/);
  assert.match(layout, /PLUGIN_DRAWER_WIDTH_DELTA = 32/);
  assert.match(layout, /setPluginOverlayExpanded\(pluginWidth > 0\);/);
});

test('布局模块守卫：键已升 v4、默认宽度走视口 40%、还原与重置走新默认', () => {
  const source = readFileSync(
    new URL('../src/host/quickchat/QuickChatWidget.layout.ts', import.meta.url),
    'utf8',
  );
  assert.match(source, /QUICK_CHAT_WIDTH_KEY = 'wharttest\.quickchatWidth\.v4'/);
  assert.match(source, /QUICK_CHAT_WIDTH_LEGACY_KEY = 'wharttest\.quickchatWidth\.v3'/);
  // 默认宽度不再取拖拽上限（drawerMaxWidth），而是视口 40% 的纯函数。
  assert.doesNotMatch(source, /clampDrawerWidth\(drawerMaxWidth\(\)\)/);
  assert.match(source, /computeDrawerDefaultWidth\(viewport, DRAWER_MIN_WIDTH\)/);
  assert.doesNotMatch(source, /\b620\b/);
  assert.match(source, /const resetDrawerWidth = \(\) => \{\s*setPluginOverlayExpanded\(false\);\s*setDrawerWidth\(drawerDefaultWidth\(\)\);\s*\};/);
  // 键盘 Enter/Space 还原默认也走新默认（drawerDefaultWidth 紧跟在 minWidth 之前）
  assert.match(source, /drawerDefaultWidth\(\),\s*DRAWER_MIN_WIDTH,\s*viewport,/);
});
