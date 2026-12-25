/**
 * 登录页颜色的 Token 红线（WHTEST-1215）。
 *
 * 原缺陷：login.css 给呼吸光斑新增三个硬编码 RGB 三元组（#5dcd76 / #9adf3c / #14bafe），违反「颜色一律语义 Token、
 * 禁新增品牌色字面量」；其中 #14bafe 还是 DESIGN-DECISIONS D23 登记为「待业主裁决」的 logo 渐变残留，被未经裁决地
 * 带进了生产 UI。现在光斑只引用 theme.css 语义 Token（裁决见 D30），这里守住四件事：
 * 不出现字面量、引用的 Token 真实存在、品牌蓝解析为品牌唯一值、裁决已按协议登记。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const repoRoot = path.resolve(webSrc, '../../..');
const read = (root: string, rel: string): string => fs.readFileSync(path.join(root, rel), 'utf8');

const loginCss = read(webSrc, 'styles/login.css');
const themeCss = read(webSrc, 'styles/_theme.scss');
const decisions = read(repoRoot, 'docs/设计规范裁决记录.md');

const stripComments = (css: string): string => css.replace(/\/\*[\s\S]*?\*\//g, ' ');

/** 取选择器对应规则块的正文（按花括号配平；与 tableHeaderStyles.test.ts 同写法）。 */
function blockBody(css: string, selectorStart: string): string {
  const start = css.indexOf(selectorStart);
  assert.notEqual(start, -1, '找不到规则块 ' + selectorStart);
  const open = css.indexOf('{', start);
  let depth = 0;
  for (let i = open; i < css.length; i += 1) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(open + 1, i);
    }
  }
  throw new Error('规则块没有闭合：' + selectorStart);
}

const customProperties = (block: string): Map<string, string> =>
  new Map(
    [...block.matchAll(/(--[\w-]+)\s*:\s*([^;]+);/g)].map((match) => [match[1], match[2].trim()] as const),
  );

const escapeRegExp = (text: string): string => text.replace(/[.*+?^{}()|[\]\\]/g, '\\$&');

test('WHTEST-1215：呼吸光斑不再写 RGB 字面量，--login-glow-* 全部解析到 theme.css 里真实声明的语义 Token', () => {
  const page = customProperties(blockBody(loginCss, '.login-page {'));
  const glow = [...page.entries()].filter(([name]) => name.startsWith('--login-glow-'));
  const colorStops = glow.filter(([, value]) => value.startsWith('var('));

  assert.deepEqual(
    colorStops,
    [
      ['--login-glow-blue', 'var(--accent-rgb)'],
      ['--login-glow-green', 'var(--success-rgb)'],
      ['--login-glow-teal', 'var(--cyan-rgb)'],
    ],
    '光斑三色 = 品牌蓝 + 绿 + 蓝绿，逐个引用语义 Token',
  );
  // 剩下的 --login-glow-* 只能是透明度数值。
  for (const [name, value] of glow.filter(([, value]) => !value.startsWith('var('))) {
    assert.match(value, /^[\d.]+$/, name + ' 只能是 Token 引用或透明度数值，实际：' + value);
  }

  // 引用的 Token 必须是 theme.css 声明过的（浅色根即 Token 事实源）。
  const lightRoot = blockBody(themeCss, ':root {');
  for (const [, value] of colorStops) {
    const token = /^var\((--[\w-]+)\)$/.exec(value);
    assert.ok(token, '光斑颜色只能引用单个语义 Token，实际：' + value);
    assert.match(
      lightRoot,
      new RegExp('(?:^|\\s)' + escapeRegExp(token[1]) + '\\s*:'),
      value + ' 引用的 ' + token[1] + ' 应在 theme.css 的 :root 里声明',
    );
  }

  // 光斑确实消费这三个变量（否则上面的声明只是摆设）。
  const blob = blockBody(loginCss, '.login-backdrop-blob,');
  for (const [name] of colorStops) {
    assert.match(blob, new RegExp('rgba\\(var\\(' + escapeRegExp(name) + '\\), var\\(--login-glow-alpha\\)\\)'));
  }
  assert.doesNotMatch(blob, /\d+\s*,\s*\d+\s*,\s*\d+\s*,/);
});

test('login.css 不再出现任何 RGB 三元组字面量，缺陷里的三个颜色（含 #14bafe）全文件不可见', () => {
  const css = stripComments(loginCss);
  assert.doesNotMatch(css, /--[\w-]+\s*:\s*\d+\s*,\s*\d+\s*,\s*\d+\s*;/, '自定义属性不得再赋 RGB 三元组');
  for (const literal of ['93, 205, 118', '154, 223, 60', '20, 186, 254', '#5dcd76', '#9adf3c', '#14bafe']) {
    assert.equal(
      css.toLowerCase().includes(literal),
      false,
      literal + ' 不得回到 login.css（品牌 / 装饰色一律走语义 Token）',
    );
  }
});

test('文件头「零硬编码明暗色值」成立：所有产出可见颜色的声明都不含 hex / rgb 数字字面量', () => {
  const css = stripComments(loginCss);
  const colorDeclaration =
    /(?:^|[^-\w])(color|background|background-color|background-image|border|border-color|box-shadow|fill|stroke|outline|outline-color|caret-color)\s*:\s*([^;{}]+);/g;
  const offenders = [...css.matchAll(colorDeclaration)]
    .map((match) => match[1] + ': ' + match[2].trim())
    .filter((declaration) => /#[\da-f]{3,8}\b|\brgba?\(\s*\d/i.test(declaration));
  assert.deepEqual(offenders, [], '可见颜色只准用语义 Token：\n' + offenders.join('\n'));
});

test('品牌蓝只用品牌唯一值：--accent-rgb 在明暗两档都解析为 --btn-primary-bg（#00AAF7 = 0, 170, 247）', () => {
  const themes: readonly [string, string][] = [
    ['浅色', blockBody(themeCss, ':root {')],
    ['深色', blockBody(themeCss, '&[data-theme="dark"] {')],
  ];
  for (const [label, block] of themes) {
    assert.match(block, /--btn-primary-bg:\s*#00AAF7;/i, label + '档品牌主色');
    assert.match(block, /--apple-blue-rgb:\s*0,\s*170,\s*247;/, label + '档品牌蓝三元组');
    assert.match(
      block,
      /--accent-rgb:\s*(?:var\(--apple-blue-rgb\)|0,\s*170,\s*247);/,
      label + '档 --accent-rgb 必须就是品牌主色，不得另立色值',
    );
    // 另外两档品牌色同样只有唯一值。
    assert.match(block, /--btn-primary-hover:\s*#00A0E9;/i);
    assert.match(block, /--btn-primary-active:\s*#0090DC;/i);
  }
});

test('登录页只引用 theme.css 语义 Token 与本页 --login-* 派生变量，不用设计包字面 Token（--wt-* / --brand-*）', () => {
  const declared = new Set([...stripComments(themeCss).matchAll(/(--[\w-]+)\s*:/g)].map((match) => match[1]));
  const used = new Set([...stripComments(loginCss).matchAll(/var\(\s*(--[\w-]+)/g)].map((match) => match[1]));
  assert.ok(used.size > 10, 'login.css 应引用一批 Token');
  for (const name of used) {
    assert.doesNotMatch(name, /^--(wt|brand)-/, '页面代码禁用设计包字面 Token：' + name);
    if (!name.startsWith('--login-')) {
      assert.equal(declared.has(name), true, 'login.css 引用的 ' + name + ' 应在 theme.css 声明');
    }
  }
});

test('裁决登记：D30（WHTEST-1215）六字段齐备、不登记字面量豁免；#14bafe 仍留在 D23 待业主裁决', () => {
  const start = decisions.indexOf('\n### D30 ');
  assert.notEqual(start, -1, 'DESIGN-DECISIONS 应有 D30');
  const section = decisions.slice(start + 1, decisions.indexOf('\n---', start + 1));
  assert.match(section, /WHTEST-1215/);
  for (const field of ['冲突', '设计包依据', '项目实际', '采用标准', '裁决原因', '例外许可']) {
    assert.match(section, new RegExp('^- \\*\\*' + field + '\\*\\*', 'm'), 'D30 缺少字段：' + field);
  }
  // 偏差两头都要记：红线一侧的字面量出处，与被带进生产路径的待裁决残留色。
  assert.match(section, /93, 205, 118/);
  assert.match(section, /#14bafe/);
  // 不给字面量开豁免；残留色的收敛不代业主裁决，仍归 D23。
  assert.match(section, /不登记字面量豁免/);
  assert.match(section, /仍归 D23 待业主裁决/);
  assert.match(decisions, /^\| D30 \|[^\n]*WHTEST|#14bafe 仍归 D23/m);
  assert.match(decisions, /^\| 2026-12-09 \| 增补 D30（WHTEST-1215）/m);

  // D23 的待裁决登记原样保留：没被顺手改成「已收敛」，也没被删。
  const d23 = decisions.slice(decisions.indexOf('\n### D23 '), decisions.indexOf('\n### D24 '));
  assert.match(d23, /#14bafe/);
  assert.match(d23, /待业主裁决/);
});
