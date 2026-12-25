/**
 * 登录页只保留「粒子成形」单一方案的契约与样式守卫。
 *
 * 锁住四件事：
 * 1. LoginPage 固定渲染粒子成形方案，不再有方案切换器 / 方案菜单 / 预设本地存储与其他方案 id；
 * 2. 其他 14 套方案的文件与分支已清理（基础 10 套画布与预设清单删除，Showcase 仅保留粒子）；
 * 3. login.css / login-showcase.css 零硬编码色值，所有 var(--*) 均已声明；
 * 4. LoginPage.tsx 加载顺序正确（login-showcase.css 在 login.css 之后）且输入信号已接线。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const stripComments = (css: string): string => css.replace(/\/\*[\s\S]*?\*\//g, ' ');

const loginPage = read('pages/LoginPage.tsx');
const stagesSrc = read('pages/LoginShowcaseStages.tsx');
const canvasSrc = read('pages/LoginShowcaseCanvas.tsx');
const showcaseCss = read('styles/login-showcase.css');
const loginCss = read('styles/login.css');
const themeCss = read('styles/_theme.scss');

const REMOVED_PRESET_IDS = [
  'terminal',
  'swiss',
  'aurora',
  'radar',
  'editorial',
  'blueprint',
  'deck',
  'cinema',
  'bento',
  'zen',
  'shield',
  'spotlight',
  'river',
  'goo',
];

const presetIdsIn = (src: string): string[] => [...src.matchAll(/data-preset="([^"]+)"/g)].map((m) => m[1]);

test('单一方案：LoginPage 固定粒子成形，移除方案切换器 / 菜单 / 快捷键 / 本地存储与预设清单', () => {
  assert.match(loginPage, /data-preset="particles"/);
  assert.match(loginPage, /data-tone="light"/);
  assert.deepEqual([...new Set(presetIdsIn(loginPage))], ['particles']);
  assert.doesNotMatch(loginPage, /login-switcher|login-preset-|\bPopover\b/);
  assert.doesNotMatch(loginPage, /LOGIN_PRESETS|loadSavedLoginPreset|saveLoginPreset|findLoginPreset|isShowcasePreset/);
  assert.doesNotMatch(loginPage, /wharttest\.login\.preset|localStorage|ArrowLeft|ArrowRight|keydown/);
  assert.doesNotMatch(loginPage, /LoginSceneCanvas/);
  assert.match(loginPage, /<LoginShowcaseStage\b/);
  assert.match(loginPage, /<LoginShowcaseCanvas\b/);
  assert.ok(loginPage.includes("<Slot id=\"login.provider\" contextData={{ placement: 'login-card' }} />"));
  for (const id of REMOVED_PRESET_IDS) {
    assert.doesNotMatch(
      loginPage,
      new RegExp(`[\"']${id}[\"']|case '${id}'`),
      `LoginPage 不应再引用其他方案 ${id}`,
    );
  }
});

test('粒子舞台左侧文案层级对齐官网 hero：眉题 / 标题 / 副标题强调', () => {
  const required = [
    'AI 智能验证与质量保障平台',
    '功能即插件',
    'AI Coding 时代的',
    '质量防线',
    '每一次 AI 代码提交，自动对齐需求基线、执行回归并留存可审计证据。',
    '变更即验证，交付即可信。',
  ];
  for (const text of required) {
    assert.ok(stagesSrc.includes(text), `粒子舞台缺少官网 hero 文案：${text}`);
  }
  const enRequired = [
    'AI Verification & Quality Assurance Platform',
    'Plugins as Features',
    'Quality Defense for the ',
    'AI Coding Era',
    'Verify on change. Ship with trust.',
  ];
  for (const text of enRequired) {
    assert.ok(stagesSrc.includes(text), `粒子舞台缺少英文对应文案：${text}`);
  }

  const eyebrowIdx = stagesSrc.indexOf('className="sc-eyebrow');
  const headlineIdx = stagesSrc.indexOf('<Headline copy={copy} />');
  const subIdx = stagesSrc.indexOf('className="sc-sub"');
  const leadIdx = stagesSrc.indexOf('<strong className="sc-lead">');
  assert.ok(eyebrowIdx > 0 && headlineIdx > eyebrowIdx, '眉题位于标题上方');
  assert.ok(subIdx > headlineIdx && leadIdx > subIdx, '强调句必须位于副标题内');
  assert.equal(stagesSrc.includes('sc-hint'), false, '互动提示文案已移除');

  for (const cls of ['sc-eyebrow', 'sc-eyebrow-dot', 'sc-eyebrow-tag', 'sc-lead']) {
    assert.match(showcaseCss, new RegExp(`\\.${cls}\\b`), `样式缺少 .${cls}`);
  }
});

test('已删除基础 10 套画布与 15 套预设清单，Showcase 舞台与画布只剩粒子方案', () => {
  assert.equal(fs.existsSync(path.join(webSrc, 'pages/LoginSceneCanvas.tsx')), false);
  assert.equal(fs.existsSync(path.join(webSrc, 'pages/LoginPage.presets.ts')), false);

  assert.match(stagesSrc, /stage-particles/);
  assert.match(stagesSrc, /data-particle-anchor/);
  assert.doesNotMatch(stagesSrc, /SpotlightBackdrop|spot-layer|stage-shield|stage-river|stage-goo/);
  for (const id of REMOVED_PRESET_IDS) {
    assert.doesNotMatch(stagesSrc, new RegExp(`case '${id}'`), `舞台不应再有 ${id} 分支`);
  }

  assert.match(canvasSrc, /function createParticleScene\(/);
  assert.doesNotMatch(canvasSrc, /createShieldScene|createRiverScene|createGooScene|function createScene\b/);
  for (const id of REMOVED_PRESET_IDS) {
    assert.doesNotMatch(canvasSrc, new RegExp(`case '${id}'`), `画布不应再有 ${id} 分支`);
  }
  // 粒子画布保留既有质量属性：输入信号联动、reduced-motion 静帧、隐藏页面停止 rAF。
  assert.match(canvasSrc, /typedAt/);
  assert.match(canvasSrc, /prefers-reduced-motion/);
  assert.match(canvasSrc, /document\.hidden/);
  assert.match(canvasSrc, /visibilitychange/);
});

test('login.css / login-showcase.css 零硬编码色值，所有 var(--*) 均已声明', () => {
  const colorDecl =
    /(?:^|[^-\w])(color|background|background-color|background-image|border|border-color|box-shadow|fill|stroke|outline|outline-color|caret-color|-webkit-text-stroke)\s*:\s*([^;{}]+);/g;
  for (const [label, css] of [
    ['login.css', loginCss],
    ['login-showcase.css', showcaseCss],
  ] as const) {
    const cleaned = stripComments(css);
    const offenders = [...cleaned.matchAll(colorDecl)]
      .map((m) => `${m[1]}: ${m[2].trim()}`)
      .filter((d) => /#[\da-f]{3,8}\b|\brgba?\(\s*\d/i.test(d));
    assert.deepEqual(offenders, [], `${label} 可见颜色不得硬编码：\n${offenders.join('\n')}`);
  }

  const declared = new Set(
    [...`${stripComments(themeCss)}\n${stripComments(loginCss)}\n${stripComments(showcaseCss)}`.matchAll(/(--[\w-]+)\s*:/g)].map(
      (m) => m[1],
    ),
  );
  const used = new Set(
    [...`${stripComments(loginCss)}\n${stripComments(showcaseCss)}`.matchAll(/var\(\s*(--[\w-]+)/g)].map(
      (m) => m[1],
    ),
  );
  for (const name of used) {
    assert.doesNotMatch(name, /^--(wt|brand)-/, `禁用设计包字面 Token：${name}`);
    assert.equal(declared.has(name), true, `登录页样式引用的 ${name} 未声明`);
  }
});

test('登录页样式只保留粒子方案与公共壳层，不含其他方案 / 方案切换器样式', () => {
  assert.deepEqual([...new Set(presetIdsIn(showcaseCss))], ['particles']);
  for (const id of REMOVED_PRESET_IDS) {
    assert.doesNotMatch(showcaseCss, new RegExp(`data-preset="${id}"`), `样式不应再有 ${id}`);
    assert.doesNotMatch(loginCss, new RegExp(`data-preset="${id}"`), `登录壳层样式不应再有 ${id}`);
  }
  assert.doesNotMatch(loginCss, /login-switcher|login-preset-|stage-terminal|stage-swiss|stage-aurora|stage-radar|stage-editorial|stage-blueprint|stage-deck|stage-cinema|stage-bento|stage-zen/);
  assert.doesNotMatch(showcaseCss, /stage-shield|stage-spotlight|stage-river|stage-goo|spot-layer|--spot-r/);
  assert.match(showcaseCss, /\.stage-particles\b/);
  assert.match(loginCss, /\.login-page\b/);
  assert.match(loginCss, /\.login-form\b/);
});

test('LoginPage.tsx CSS 加载顺序与互动信号接线正确', () => {
  const baseIdx = loginPage.indexOf("import '../styles/login.css';");
  const showcaseIdx = loginPage.indexOf("import '../styles/login-showcase.css';");
  assert.ok(baseIdx !== -1 && showcaseIdx > baseIdx, 'login-showcase.css 必须在 login.css 之后引入');
  assert.equal((loginPage.match(/markTyped\(\);/g) ?? []).length, 2, '邮箱与密码输入均需触发 markTyped');
  assert.match(loginPage, /<LoginShowcaseCanvas\b/);
  assert.match(loginPage, /<LoginShowcaseStage\b/);
});
