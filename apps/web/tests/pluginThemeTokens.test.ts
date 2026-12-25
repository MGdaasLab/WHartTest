/**
 * 宿主推给 T2 插件页面的主题变量（用户 2026-12-02：「深色模式下颜色和其它页面不一样，要统一」）。
 *
 * 宿主真正的主题是 `apps/web/src/styles/_theme.scss`，之前推给插件 iframe 的却是 ui-kit 里另一套旧的 6 个值。
 * 现在 ui-kit 用 `T2_PLUGIN_THEME_TOKENS` 列出要推的 _theme.scss 设计变量、`collectPluginThemeTokens()` 现读实时值，
 * `PluginIframe` 发 `theme` 消息时把真实值并进 `tokens`。这里用 node --test 直接执行 ui-kit 源码，并钉住 PluginIframe 的接线。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { stripTypeScriptTypes } from 'node:module';
import {
  T2_PLUGIN_THEME_TOKENS,
  WHARTTEST_TOKENS,
  collectPluginThemeTokens,
} from '../../../packages/ui-kit/src/index.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const webSrc = path.resolve(__dirname, '../src');

/**
 * _theme.scss 里各个选择器块声明的自定义属性（名称 → 值）。注释先剥掉；`{` 压栈、`}` 出栈，
 * 选择器栈会把 SCSS 嵌套里的 `&[data-theme="dark"]` 归一成 `:root[data-theme="dark"]`；清单里的每个名字都必须真实声明。
 */
function declaredCustomProperties(css: string): Map<string, Map<string, string>> {
  const declared = new Map<string, Map<string, string>>();
  const selectors: string[] = [];
  const contexts: string[] = [];
  let buffer = '';
  let quote: string | null = null;
  const resolveSelector = (parent: string, selector: string): string => {
    if (!parent) return selector;
    if (selector.startsWith('&')) return `${parent}${selector.slice(1)}`;
    return `${parent} ${selector}`;
  };
  const flush = () => {
    const match = /^\s*(--[\w-]+)\s*:\s*([^;]+?)\s*$/.exec(buffer);
    if (match?.[1] && match[2] !== undefined) {
      const context = contexts.at(-1) ?? '';
      let names = declared.get(context);
      if (!names) {
        names = new Map();
        declared.set(context, names);
      }
      names.set(match[1], match[2]);
    }
    buffer = '';
  };
  const source = css.replace(/\/\*[\s\S]*?\*\//g, '');
  for (const ch of source) {
    if (quote) {
      buffer += ch;
      if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
      buffer += ch;
    } else if (ch === '{') {
      const selector = buffer.trim().replace(/\s+/g, ' ');
      selectors.push(selector);
      contexts.push(resolveSelector(selectors.at(-2) ?? '', selector));
      buffer = '';
    } else if (ch === '}') {
      flush();
      selectors.pop();
      contexts.pop();
      buffer = '';
    } else if (ch === ';') {
      flush();
      buffer = '';
    } else {
      buffer += ch;
    }
  }
  return declared;
}

/** 给 node 装上最小的 document / getComputedStyle：只认 `values` 里的名字，其余读成空串。 */
function installStyleStub(values: Record<string, string>) {
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const originalGetComputedStyle = Object.getOwnPropertyDescriptor(globalThis, 'getComputedStyle');
  const html = { tag: 'html' };
  const reads: string[] = [];
  const roots: unknown[] = [];
  Object.defineProperty(globalThis, 'document', { configurable: true, value: { documentElement: html } });
  Object.defineProperty(globalThis, 'getComputedStyle', {
    configurable: true,
    writable: true,
    value: (element: unknown) => {
      roots.push(element);
      return {
        getPropertyValue(name: string) {
          reads.push(name);
          return values[name] ?? '';
        },
      };
    },
  });
  return {
    html,
    reads,
    roots,
    restore() {
      if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
      else delete (globalThis as Record<string, unknown>).document;
      if (originalGetComputedStyle) Object.defineProperty(globalThis, 'getComputedStyle', originalGetComputedStyle);
      else delete (globalThis as Record<string, unknown>).getComputedStyle;
    },
  };
}

test('推送清单：没有重复项，都是合法的自定义属性名，且都是 _theme.scss 里声明过的', () => {
  const names: string[] = [...T2_PLUGIN_THEME_TOKENS];
  assert.ok(names.length > 0);
  assert.equal(new Set(names).size, names.length, '清单里有重复项');
  for (const name of names) {
    assert.match(name, /^--[a-z0-9]+(-[a-z0-9]+)*$/, `${name} 不是合法的自定义属性名`);
  }

  const themeCss = fs.readFileSync(path.join(repoRoot, 'apps/web/src/styles/_theme.scss'), 'utf8');
  const declared = declaredCustomProperties(themeCss);
  const light = declared.get(':root');
  const dark = declared.get(':root[data-theme="dark"]');
  assert.ok(light && light.size > 0, '没解析出 _theme.scss 的 :root 变量块');
  assert.ok(dark && dark.size > 0, "没解析出 _theme.scss 的 :root[data-theme=\"dark\"] 变量块");
  for (const name of names) {
    assert.ok(light.has(name), `${name} 没有在 _theme.scss 的 :root 里声明`);
  }
  // _theme.scss 里没有的名字不要列进来（比如 --text-quaternary）；推了也是空值，只会让清单和样式表对不上。
  assert.equal(light.has('--text-quaternary'), false);
  assert.equal(names.includes('--text-quaternary'), false);
});

test('推送清单本身就是契约：逐项一致（底色 / 边框 / 文字 / 字号行高 / 强调 / 主按钮 / 语义色 / 阴影遮罩 / 圆角字体 / JSON 语法色）', () => {
  assert.deepEqual([...T2_PLUGIN_THEME_TOKENS], [
    // 底色
    '--bg',
    '--page-bg',
    '--surface',
    '--surface-soft',
    '--surface-muted',
    '--surface-hover',
    '--table-head',
    '--row-hover',
    '--kbd-bg',
    // 边框
    '--border',
    '--border-soft',
    '--border-strong',
    '--card-border',
    '--input-border',
    '--input-bg',
    // 文字
    '--text',
    '--text-secondary',
    '--text-tertiary',
    '--text-1',
    '--text-2',
    '--text-3',
    '--text-4',
    '--text-5',
    '--text-ph',
    '--text-inverse',
    '--icon-muted',
    // 强调
    '--accent',
    '--accent-hover',
    '--accent-ink',
    '--accent-soft',
    '--accent-rgb',
    '--ring',
    // 主按钮
    '--btn-primary-bg',
    '--btn-primary-hover',
    '--btn-primary-text',
    // 语义色
    '--success',
    '--success-ink',
    '--success-soft',
    '--warning',
    '--warning-ink',
    '--warning-soft',
    '--danger',
    '--danger-soft',
    '--purple',
    '--purple-soft',
    '--cyan',
    '--cyan-soft',
    // 阴影 / 遮罩
    '--shadow-card',
    '--shadow-card-hover',
    '--shadow-pop',
    '--overlay-scrim',
    '--drawer-scrim',
    // 圆角 / 字体
    '--radius',
    '--radius-sm',
    '--radius-xs',
    '--font-ui',
    '--font-mono',
    // 字号 / 行高阶梯（根目录《AntDesign.md》§2）
    '--fs-xs',
    '--fs-sm',
    '--fs-md',
    '--fs-lg',
    '--fs-xl',
    '--lh-xs',
    '--lh-sm',
    '--lh-md',
    '--lh-lg',
    '--lh-xl',
    // JSON 语法色
    '--json-key',
    '--json-str',
    '--json-num',
    '--json-bool',
    '--json-null',
  ]);
});

test('没有 DOM、或没有 getComputedStyle 时返回空对象，不抛错', () => {
  assert.equal(typeof document, 'undefined');
  assert.equal(typeof getComputedStyle, 'undefined');
  assert.deepEqual(collectPluginThemeTokens(), {});
  // 只有 document 桩、没有 getComputedStyle（别的用例给 node 装了半个 DOM 时就是这样）也一样。
  const originalDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  Object.defineProperty(globalThis, 'document', {
    configurable: true,
    value: { documentElement: { tag: 'html' } },
  });
  try {
    assert.deepEqual(collectPluginThemeTokens(), {});
  } finally {
    if (originalDocument) Object.defineProperty(globalThis, 'document', originalDocument);
    else delete (globalThis as Record<string, unknown>).document;
  }
});

test('collectPluginThemeTokens：按清单逐个读、去掉首尾空白、空值丢弃、不缓存；默认读 <html>，也可以指定别的根', () => {
  const env = installStyleStub({
    '--surface': '  #17181C  ',
    '--border': '#262830\r\n',
    '--text': '   ',
    '--accent': '#38BDF8',
    '--font-ui': '"Source Han Sans CN", "Noto Sans SC", sans-serif',
    '--shadow-card': '0 2px 8px rgba(0, 0, 0, 0.34)',
    '--not-in-the-list': '#000000',
  });
  try {
    const tokens = collectPluginThemeTokens();
    assert.deepEqual(tokens, {
      '--surface': '#17181C',
      '--border': '#262830',
      '--accent': '#38BDF8',
      '--shadow-card': '0 2px 8px rgba(0, 0, 0, 0.34)',
      '--font-ui': '"Source Han Sans CN", "Noto Sans SC", sans-serif',
    });
    // 只读清单里的名字，顺序照清单；清单外的变量不会被带出去。
    assert.deepEqual(env.reads, [...T2_PLUGIN_THEME_TOKENS]);
    assert.deepEqual(Object.keys(tokens), [...T2_PLUGIN_THEME_TOKENS].filter((name) => name in tokens));
    assert.equal('--not-in-the-list' in tokens, false);
    // 默认从 <html> 读。
    assert.deepEqual(env.roots, [env.html]);

    // 每次调用都现读：不返回同一个对象，也重新读一遍样式。
    env.reads.length = 0;
    const again = collectPluginThemeTokens();
    assert.notEqual(again, tokens);
    assert.deepEqual(again, tokens);
    assert.deepEqual(env.reads, [...T2_PLUGIN_THEME_TOKENS]);

    // 指定根元素时从它身上读。
    const card = { tag: 'div' };
    const fromCard = collectPluginThemeTokens(card as unknown as HTMLElement);
    assert.equal(env.roots.at(-1), card);
    assert.equal(fromCard['--surface'], '#17181C');

    // 一个都读不到时是空对象，不是 undefined。
    env.restore();
    const empty = installStyleStub({});
    try {
      assert.deepEqual(collectPluginThemeTokens(), {});
    } finally {
      empty.restore();
    }
  } finally {
    env.restore();
  }
});

/** 把 PluginIframe 里真实的对照表与函数源码原样实例化，只把它依赖的两个 ui-kit 导出交给它。 */
function loadBuildPluginThemeTokens() {
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  const block = /const LEGACY_PLUGIN_THEME_KEYS[\s\S]*?function buildPluginThemeTokens\([\s\S]*?\r?\n\}/.exec(
    iframeSrc,
  );
  assert.ok(block, 'PluginIframe 缺少 LEGACY_PLUGIN_THEME_KEYS / buildPluginThemeTokens');
  type LegacyKey = keyof typeof WHARTTEST_TOKENS.light;
  type Build = (mode: keyof typeof WHARTTEST_TOKENS) => Record<string, string>;
  return new Function(
    'WHARTTEST_TOKENS',
    'collectPluginThemeTokens',
    `${stripTypeScriptTypes(block[0])}\nreturn { build: buildPluginThemeTokens, legacyKeys: LEGACY_PLUGIN_THEME_KEYS };`,
  )(WHARTTEST_TOKENS, collectPluginThemeTokens) as {
    build: Build;
    legacyKeys: ReadonlyArray<readonly [LegacyKey, string]>;
  };
}

test('PluginIframe 推给插件的 tokens：6 个旧键名在前、值取对应设计变量的实时值；设计变量本身按原名跟在后面', () => {
  const { build, legacyKeys } = loadBuildPluginThemeTokens();
  const legacyNames = Object.keys(WHARTTEST_TOKENS.light);

  // 对照表覆盖旧调色板的每一个键，右列都是推送清单里的变量（否则永远读不到值）。
  assert.deepEqual(
    legacyKeys.map(([legacy]) => legacy),
    legacyNames,
  );
  assert.deepEqual(
    legacyKeys.map(([, source]) => source),
    ['--accent', '--bg', '--surface', '--border', '--text', '--text-secondary'],
  );
  for (const [, source] of legacyKeys) {
    assert.ok((T2_PLUGIN_THEME_TOKENS as readonly string[]).includes(source), `${source} 不在推送清单里`);
  }

  const liveDark = {
    '--accent': '#38BDF8',
    '--bg': '#0B0C0E',
    '--surface': '#17181C',
    '--border': '#262830',
    '--text': '#F4F4F5',
    '--text-secondary': '#A1A1AA',
    '--btn-primary-bg': '#F4F4F5',
  };
  const env = installStyleStub(liveDark);
  try {
    const tokens = build('dark');
    // 旧键名的值就是对应设计变量的实时值——只用旧键名的既有插件也和宿主一致。
    assert.equal(tokens['--primary-6'], '#38BDF8');
    assert.equal(tokens['--bg-workspace'], '#0B0C0E');
    assert.equal(tokens['--surface'], '#17181C');
    assert.equal(tokens['--border'], '#262830');
    assert.equal(tokens['--text-1'], '#F4F4F5');
    assert.equal(tokens['--text-2'], '#A1A1AA');
    // 旧调色板那套值（#1aa9eb、#121822、#1a2332…）一个都不会漏出去。
    for (const [key, oldValue] of Object.entries(WHARTTEST_TOKENS.dark)) {
      assert.notEqual(tokens[key], oldValue, key);
    }
    // 设计变量本身按原名都在。
    assert.equal(tokens['--accent'], '#38BDF8');
    assert.equal(tokens['--text'], '#F4F4F5');
    assert.equal(tokens['--btn-primary-bg'], '#F4F4F5');
    // 键的顺序：6 个旧键名在前，其余是读到的设计变量、按推送清单的顺序；`--surface`、`--border` 两边同名，只算一次。
    const liveOnlyNames = [...T2_PLUGIN_THEME_TOKENS].filter(
      (name) => name in liveDark && !legacyNames.includes(name),
    );
    assert.deepEqual(Object.keys(tokens).slice(0, legacyNames.length), legacyNames);
    assert.deepEqual(Object.keys(tokens).slice(legacyNames.length), liveOnlyNames);
    assert.equal(Object.keys(tokens).length, liveOnlyNames.length + legacyNames.length);
    // 读得到样式时，传 light 还是 dark 不影响结果：值只取决于此刻的样式。
    assert.deepEqual(build('light'), tokens);
  } finally {
    env.restore();
  }

  // 只有读不到的那个键才回落到旧值，读得到的照常取实时值。
  const partial = installStyleStub({ '--accent': '#0284C7', '--text': '#18181B' });
  try {
    const tokens = build('light');
    assert.equal(tokens['--primary-6'], '#0284C7');
    assert.equal(tokens['--text-1'], '#18181B');
    assert.equal(tokens['--bg-workspace'], WHARTTEST_TOKENS.light['--bg-workspace']);
    assert.equal(tokens['--surface'], WHARTTEST_TOKENS.light['--surface']);
    assert.equal(tokens['--border'], WHARTTEST_TOKENS.light['--border']);
    assert.equal(tokens['--text-2'], WHARTTEST_TOKENS.light['--text-2']);
  } finally {
    partial.restore();
  }

  // 完全读不到样式（没有 document 的测试环境）：就是旧调色板那张表。
  assert.deepEqual(build('light'), { ...WHARTTEST_TOKENS.light });
  assert.deepEqual(build('dark'), { ...WHARTTEST_TOKENS.dark });
});

test('PluginIframe 的两处 theme 消息都现读真实值；主题变化那次要等 ThemeProvider 把 data-theme 写完再读', () => {
  const iframeSrc = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');

  // ui-kit 的导出接进来了，旧的 6 个值不再被直接当成 tokens 发出去。
  assert.match(
    iframeSrc,
    /import \{\r?\n {2}WHARTTEST_TOKENS,\r?\n {2}collectPluginThemeTokens,\r?\n {2}getT2IframeSandboxAttr,\r?\n {2}type T2_PLUGIN_THEME_TOKENS,\r?\n\} from '@wharttest\/ui-kit';/,
  );
  assert.match(iframeSrc, /const live = collectPluginThemeTokens\(\);/);
  assert.match(iframeSrc, /tokens\[legacyKey\] = live\[source\] \?\? legacy\[legacyKey\];/);
  assert.match(iframeSrc, /return \{ \.\.\.tokens, \.\.\.live \};/);
  assert.doesNotMatch(iframeSrc, /tokens: WHARTTEST_TOKENS\[/);
  assert.equal(iframeSrc.match(/tokens: buildPluginThemeTokens\(/g)?.length, 2, '两处 theme 消息都要用 buildPluginThemeTokens');

  // 主题变化时的那次推送：读样式发生在下一个宏任务里（ThemeProvider 在它自己的 passive effect 里才写 data-theme，
  // 而 passive effect 子组件先于父组件执行，同步读会读到切换前的旧值），effect 清理时取消定时器。
  const effect = / {2}useEffect\(\(\) => \{\r?\n {4}\/\/ ThemeProvider[\s\S]*?\r?\n {2}\}, \[mode\]\);/.exec(iframeSrc);
  assert.ok(effect, '找不到 PluginIframe 里随 mode 变化推送主题的 effect');
  const body = effect[0];
  const timerAt = body.indexOf('window.setTimeout(() => {');
  const readAt = body.indexOf('buildPluginThemeTokens(mode)');
  assert.ok(timerAt >= 0 && readAt > timerAt, '必须先推迟到下一个宏任务，再读样式');
  assert.match(body, /\}, 0\);\r?\n {4}return \(\) => window\.clearTimeout\(timer\);/);
  // 定时器回调里照旧走端口，没有端口时走 window 消息。
  assert.match(body, /if \(portRef\.current\) \{\r?\n {8}portRef\.current\.postMessage\(themePayload\);\r?\n {8}return;\r?\n {6}\}/);
  assert.match(body, /if \(win\) win\.postMessage\(themePayload, '\*'\);/);

  // 建桥那次（completeBridgeInit）在事件回调里执行，不在提交的 effect 阶段，直接现读即可。
  const complete = /const completeBridgeInit = useCallback\(\r?\n {4}\(targetWindow: Window\) => \{[\s\S]*?\r?\n {4}\},\r?\n {4}\[[^\]]*\],\r?\n {2}\);/.exec(iframeSrc);
  assert.ok(complete, '找不到 completeBridgeInit');
  assert.match(complete[0], /tokens: buildPluginThemeTokens\(currentMode\)/);

  // 读样式只发生在发送的那一刻：模块顶层没有任何缓存。
  assert.equal(iframeSrc.match(/collectPluginThemeTokens\(\)/g)?.length, 1, 'collectPluginThemeTokens 只应在 buildPluginThemeTokens 里调用');
});

test('契约文档写明：插件只用宿主经桥推送的设计变量', () => {
  const contractDoc = fs.readFileSync(path.join(repoRoot, 'docs/前端插件契约.md'), 'utf8');
  const start = contractDoc.indexOf('T2 主题变量');
  assert.ok(start >= 0, 'FRONTEND-PLUGIN-CONTRACT.md §5 没有 theme 消息的说明');
  const section = contractDoc.slice(start, start + 1500);
  for (const token of ['_theme.scss', 'T2_PLUGIN_THEME_TOKENS', 'WHARTTEST_TOKENS', "kind: 'theme'", '仅为兼容', '`--primary-6` 即 `--accent`']) {
    assert.ok(section.includes(token), `契约文档缺 ${token}`);
  }
});
