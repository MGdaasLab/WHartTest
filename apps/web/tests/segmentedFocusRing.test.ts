/**
 * 分段器键盘焦点环（WHTEST-1213）。
 *
 * 缺陷不是缺声明，而是级联：theme.css 的 :focus-visible 规则与 .active 规则特异性相同却写在其前，
 * 后写的 box-shadow: var(--apple-shadow-card) 把焦点环整体覆盖；深色 .active 特异性更高且
 * box-shadow: none，同样覆盖——选中项被键盘聚焦时看不到任何指示，未选中项反而正常。
 *
 * 这里不数行号、不比对选择器原文，而是用一个只认「特异性 + 源顺序」的迷你级联，对
 * 「4 族 × 明暗 × 选中与否 × 聚焦与否」逐格算出 box-shadow 的最终赢家。遇到算不了、又可能命中目标元素的
 * 选择器直接报错，不静默放过（宁可在守卫里补语法，也不漏掉一条会吞掉焦点环的规则）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const themeCss = read('styles/_theme.scss');
const loginCss = read('styles/login.css');

const FOCUS_RING = '0 0 0 2px var(--ring)';
const LOGIN_FOCUS_RING = 'var(--apple-shadow-card), 0 0 0 3px var(--ring)';

const normalize = (value: string | undefined): string => (value ?? '').replace(/\s+/g, ' ').trim();

/* ==================== 迷你 CSS 级联：只实现这批选择器用到的语法 ==================== */

/** 文档里的一个节点；一条从 html 到目标元素的 Node 数组就是一次求值的上下文。 */
interface Node {
  tag: string;
  classes: readonly string[];
  attrs: Readonly<Record<string, string>>;
  /** 元素当前处于的伪类状态：focus-visible / focus / hover … */
  states: readonly string[];
}

interface Rule {
  selectors: string[];
  /** 块内声明（后写覆盖先写）。 */
  decls: Map<string, string>;
  /** 源顺序；多张样式表按加载顺序拼在一起时跨表递增。 */
  order: number;
}

type Spec = readonly [number, number, number];

const compare = (a: Spec, b: Spec): number => a[0] - b[0] || a[1] - b[1] || a[2] - b[2];

/** 按顶层分隔符切分：引号内、括号内的分隔符不算。 */
function splitTopLevel(text: string, separator: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let quote: string | null = null;
  let start = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote !== null) {
      if (ch === '\\') i += 1;
      else if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") quote = ch;
    else if (ch === '(' || ch === '[') depth += 1;
    else if (ch === ')' || ch === ']') depth -= 1;
    else if (ch === separator && depth === 0) {
      parts.push(text.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(text.slice(start).trim());
  return parts.filter((part) => part !== '');
}

function parseDeclarations(body: string): Map<string, string> {
  const declarations = new Map<string, string>();
  for (const declaration of splitTopLevel(body, ';')) {
    const colon = declaration.indexOf(':');
    if (colon > 0) {
      declarations.set(declaration.slice(0, colon).trim().toLowerCase(), declaration.slice(colon + 1).trim());
    }
  }
  return declarations;
}

/** open 处是左花括号，返回配对的右花括号下标；引号内的花括号不算。 */
function findBlockEnd(css: string, open: number, to: number): number {
  let depth = 1;
  let quote: string | null = null;
  for (let i = open + 1; i < to; i += 1) {
    const ch = css[i];
    if (quote !== null) {
      if (ch === '\\') i += 1;
      else if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") quote = ch;
    else if (ch === '{') depth += 1;
    else if (ch === '}') {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function parseRange(css: string, from: number, to: number, out: Rule[]): void {
  let i = from;
  while (i < to) {
    while (i < to && /\s/.test(css[i])) i += 1;
    if (i >= to) break;
    // 前导（选择器或 @ 规则）到第一个顶层分号 / 左右花括号为止。
    let depth = 0;
    let quote: string | null = null;
    let at = -1;
    for (let j = i; j < to; j += 1) {
      const ch = css[j];
      if (quote !== null) {
        if (ch === '\\') j += 1;
        else if (ch === quote) quote = null;
      } else if (ch === '"' || ch === "'") quote = ch;
      else if (ch === '(' || ch === '[') depth += 1;
      else if (ch === ')' || ch === ']') depth -= 1;
      else if (depth === 0 && (ch === ';' || ch === '{' || ch === '}')) {
        at = j;
        break;
      }
    }
    if (at < 0) break;
    const prelude = css.slice(i, at).trim();
    if (css[at] !== '{') {
      i = at + 1; // 「@import …;」之类的语句型 @ 规则，或游离的右花括号
      continue;
    }
    const end = findBlockEnd(css, at, to);
    assert.notEqual(end, -1, '样式表有未闭合的规则块：' + prelude.slice(0, 60));
    if (prelude.startsWith('@')) {
      // 条件组的嵌套规则按「条件恒成立」展开：宁多算一条覆盖，也不漏。
      if (/^@(media|supports|layer|container|scope)\b/.test(prelude)) parseRange(css, at + 1, end, out);
    } else {
      out.push({
        selectors: splitTopLevel(prelude, ','),
        decls: parseDeclarations(css.slice(at + 1, end)),
        order: out.length,
      });
    }
    i = end + 1;
  }
}

/** 解析一张样式表；传入共享的 out 时 order 跨表连续，用于按加载顺序拼接多张表。 */
function parseSheet(css: string, out: Rule[] = []): Rule[] {
  const text = css.replace(/\/\*[\s\S]*?\*\//g, ' ');
  parseRange(text, 0, text.length, out);
  return out;
}

interface Compound {
  tag: string | null;
  classes: string[];
  attrs: { name: string; value: string | null }[];
  pseudos: string[];
  pseudoElement: boolean;
}

interface ParsedSelector {
  compounds: Compound[];
  /** child[k]：第 k 个 compound 与前一个之间是否是子代组合器（>）。 */
  child: boolean[];
}

/** 解析一个复合选择器；遇到这里用不到的语法返回 null（由调用方决定是跳过还是报错）。 */
function parseCompound(text: string): Compound | null {
  const compound: Compound = { tag: null, classes: [], attrs: [], pseudos: [], pseudoElement: false };
  let rest = text;
  while (rest !== '') {
    const match = /^(::[\w-]+|:[\w-]+|\*|[a-zA-Z][\w-]*|\.[\w-]+|\[[^\]]*\])/.exec(rest);
    if (!match) return null;
    const token = match[0];
    rest = rest.slice(token.length);
    if (token.startsWith('::')) compound.pseudoElement = true;
    else if (token.startsWith(':')) compound.pseudos.push(token.slice(1));
    else if (token.startsWith('.')) compound.classes.push(token.slice(1));
    else if (token.startsWith('[')) {
      const attr = /^\[\s*([-\w]+)\s*(?:=\s*("[^"]*"|'[^']*'|[^\]\s]+)\s*)?\]$/.exec(token);
      if (!attr) return null;
      compound.attrs.push({ name: attr[1], value: attr[2] ? attr[2].replace(/^["']|["']$/g, '') : null });
    } else if (token === '*') compound.tag = null;
    else if (compound.tag === null) compound.tag = token.toLowerCase();
    else return null;
  }
  return compound;
}

/** 按组合器切成复合选择器；兄弟组合器（~ / +）这里用不到，返回 null。 */
function splitCompounds(selector: string): { text: string; child: boolean }[] | null {
  const parts: { text: string; child: boolean }[] = [];
  let buffer = '';
  let pendingChild = false;
  let depth = 0;
  let quote: string | null = null;
  const flush = (): void => {
    const text = buffer.trim();
    buffer = '';
    if (text === '') return;
    parts.push({ text, child: pendingChild });
    pendingChild = false;
  };
  for (let i = 0; i < selector.length; i += 1) {
    const ch = selector[i];
    if (quote !== null) {
      buffer += ch;
      if (ch === '\\') {
        buffer += selector[i + 1] ?? '';
        i += 1;
      } else if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      buffer += ch;
      continue;
    }
    if (ch === '(' || ch === '[') depth += 1;
    else if (ch === ')' || ch === ']') depth -= 1;
    if (depth === 0 && /\s/.test(ch)) {
      flush();
      continue;
    }
    if (depth === 0 && (ch === '>' || ch === '~' || ch === '+')) {
      if (ch !== '>') return null;
      flush();
      pendingChild = true;
      continue;
    }
    buffer += ch;
  }
  flush();
  return parts;
}

function parseSelector(selector: string): ParsedSelector | null {
  const parts = splitCompounds(selector);
  if (!parts || parts.length === 0) return null;
  const compounds: Compound[] = [];
  for (const part of parts) {
    const compound = parseCompound(part.text);
    if (!compound) return null;
    compounds.push(compound);
  }
  return { compounds, child: parts.map((part) => part.child) };
}

function matchesCompound(compound: Compound, node: Node): boolean {
  if (compound.pseudoElement) return false; // 伪元素盒不是元素本身
  if (compound.tag !== null && compound.tag !== node.tag) return false;
  if (!compound.classes.every((name) => node.classes.includes(name))) return false;
  const attrsMatch = compound.attrs.every(
    ({ name, value }) => name in node.attrs && (value === null || node.attrs[name] === value),
  );
  if (!attrsMatch) return false;
  return compound.pseudos.every((pseudo) => {
    if (pseudo === 'root') return node.tag === 'html';
    return node.states.includes(pseudo);
  });
}

function matches(selector: ParsedSelector, path: readonly Node[]): boolean {
  const at = (k: number, nodeIndex: number): boolean => {
    if (!matchesCompound(selector.compounds[k], path[nodeIndex])) return false;
    if (k === 0) return true;
    if (selector.child[k]) return nodeIndex > 0 && at(k - 1, nodeIndex - 1);
    for (let i = nodeIndex - 1; i >= 0; i -= 1) {
      if (at(k - 1, i)) return true;
    }
    return false;
  };
  return at(selector.compounds.length - 1, path.length - 1);
}

function specificity(selector: ParsedSelector): Spec {
  let b = 0;
  let c = 0;
  for (const compound of selector.compounds) {
    b += compound.classes.length + compound.attrs.length + compound.pseudos.length;
    c += (compound.tag === null ? 0 : 1) + (compound.pseudoElement ? 1 : 0);
  }
  return [0, b, c];
}

/** 算出某属性在该上下文里的最终赢家（特异性高者优先，同特异性后写者优先）。 */
function compute(rules: Rule[], path: readonly Node[], property: string): { value?: string; selector: string } {
  const target = path[path.length - 1];
  // 目标元素身上能被选择器点名的记号：类名与标签名。一个都不提的选择器不可能命中它。
  const tokens = [...target.classes, target.tag];
  const mentionsTarget = (selector: string): boolean =>
    tokens.some((token) => new RegExp('(^|[^\\w-])' + token + '(?![\\w-])').test(selector));
  let best: { spec: Spec; order: number; value: string; selector: string } | null = null;
  for (const rule of rules) {
    const value = rule.decls.get(property);
    if (value === undefined) continue;
    let winner: { spec: Spec; selector: string } | null = null;
    for (const selector of rule.selectors) {
      if (!mentionsTarget(selector)) continue;
      const parsed = parseSelector(selector);
      if (!parsed) {
        throw new Error('迷你级联算不了这条可能命中目标元素的选择器，请在本守卫里补语法：' + selector);
      }
      if (!matches(parsed, path)) continue;
      const spec = specificity(parsed);
      if (!winner || compare(spec, winner.spec) > 0) winner = { spec, selector };
    }
    if (!winner) continue;
    const wins =
      best === null ||
      compare(winner.spec, best.spec) > 0 ||
      (compare(winner.spec, best.spec) === 0 && rule.order > best.order);
    if (wins) best = { spec: winner.spec, order: rule.order, value, selector: winner.selector };
  }
  return { value: best?.value, selector: best ? best.selector : '(无声明)' };
}

/* ==================== 上下文 ==================== */

const element = (tag: string, classes: readonly string[], states: readonly string[] = []): Node => ({
  tag,
  classes,
  attrs: {},
  states,
});

const html = (theme: 'light' | 'dark'): Node => ({
  tag: 'html',
  classes: [],
  attrs: { 'data-theme': theme },
  states: [],
});

interface Family {
  name: string;
  className: string;
  wrapper: string | null;
}

const FAMILIES: readonly Family[] = [
  { name: '.segmented .seg', className: 'seg', wrapper: 'segmented' },
  { name: '.tab-pill', className: 'tab-pill', wrapper: null },
  { name: '.card-tab', className: 'card-tab', wrapper: null },
  { name: '.tab', className: 'tab', wrapper: null },
];

const THEMES: readonly ('light' | 'dark')[] = ['light', 'dark'];

function familyPath(family: Family, theme: 'light' | 'dark', selected: boolean, focused: boolean): Node[] {
  const classes = selected ? [family.className, 'active'] : [family.className];
  const item = element('button', classes, focused ? ['focus-visible', 'focus'] : []);
  return family.wrapper ? [html(theme), element('div', [family.wrapper]), item] : [html(theme), item];
}

/** 登录页：.login-page > .login-shell-wrap > .login-shell > .login-form-panel > .login-form-wrap > .login-tabs.segmented > .seg */
function loginPath(theme: 'light' | 'dark', selected: boolean, focused: boolean): Node[] {
  return [
    html(theme),
    element('div', ['login-page']),
    element('div', ['login-shell-wrap']),
    element('div', ['login-shell']),
    element('div', ['login-form-panel']),
    element('div', ['login-form-wrap']),
    element('div', ['login-tabs', 'segmented']),
    element('button', selected ? ['seg', 'active'] : ['seg'], focused ? ['focus-visible', 'focus'] : []),
  ];
}

const themeName = (theme: 'light' | 'dark'): string => (theme === 'dark' ? '深色' : '浅色');
const stateName = (selected: boolean, focused: boolean): string =>
  (selected ? '选中项' : '未选中项') + ' · ' + (focused ? '聚焦' : '未聚焦');

/* ==================== 用例 ==================== */

test('迷你级联自检：同特异性后写的赢、特异性高者后来居上、主题属性选择器只在对应主题命中、伪元素规则不算到元素本身', () => {
  const rules = parseSheet(
    [
      ':root .x { box-shadow: base; }',
      ':root[data-theme="dark"] .x { box-shadow: dark; }',
      ':root .x:focus-visible { box-shadow: ring; }',
      '.x::after { box-shadow: pseudo; }',
      '@media (min-width: 0) { :root .x { box-shadow: wrapped; } }',
    ].join('\n'),
  );
  const at = (theme: 'light' | 'dark', focused: boolean): Node[] => [
    html(theme),
    element('button', ['x'], focused ? ['focus-visible', 'focus'] : []),
  ];
  assert.equal(compute(rules, at('light', false), 'box-shadow').value, 'wrapped');
  assert.equal(compute(rules, at('dark', false), 'box-shadow').value, 'dark');
  assert.equal(compute(rules, at('light', true), 'box-shadow').value, 'ring');
  assert.equal(compute(rules, at('dark', true), 'box-shadow').value, 'ring');
});

test('WHTEST-1213：四族分段器在明暗主题下，选中项与未选中项被键盘聚焦时的 box-shadow 都是焦点环', () => {
  const rules = parseSheet(themeCss);
  for (const family of FAMILIES) {
    for (const theme of THEMES) {
      for (const selected of [true, false]) {
        const got = compute(rules, familyPath(family, theme, selected, true), 'box-shadow');
        const cell = family.name + ' · ' + themeName(theme) + ' · ' + stateName(selected, true);
        assert.equal(
          normalize(got.value),
          FOCUS_RING,
          cell + ' 的赢家是「' + got.selector + '」→ ' + String(got.value),
        );
      }
    }
  }
});

test('焦点环只在键盘聚焦时出现：未聚焦时选中项保持选中底影（深色为 none），任何项都不带环', () => {
  const rules = parseSheet(themeCss);
  for (const family of FAMILIES) {
    for (const theme of THEMES) {
      for (const selected of [true, false]) {
        const got = compute(rules, familyPath(family, theme, selected, false), 'box-shadow');
        const cell = family.name + ' · ' + themeName(theme) + ' · ' + stateName(selected, false);
        assert.doesNotMatch(normalize(got.value), /--ring/, cell + ' 不应带焦点环：' + got.selector);
        if (selected) {
          assert.equal(
            normalize(got.value),
            theme === 'dark' ? 'none' : 'var(--apple-shadow-card)',
            cell + ' 的选中底影被改动了：' + got.selector,
          );
        }
      }
    }
  }
});

test('登录页页签聚焦保持本页的「卡片底影 + 3px 软环」，且不依赖 login.css 与 theme.css 的加载顺序', () => {
  const orders: readonly [string, string[]][] = [
    ['login.css 在前', [loginCss, themeCss]],
    ['theme.css 在前', [themeCss, loginCss]],
  ];
  for (const [label, sheets] of orders) {
    const rules = sheets.reduce((out, css) => parseSheet(css, out), [] as Rule[]);
    for (const theme of THEMES) {
      for (const selected of [true, false]) {
        const cell = label + ' · ' + themeName(theme) + ' · ' + stateName(selected, true);
        const focused = compute(rules, loginPath(theme, selected, true), 'box-shadow');
        assert.equal(
          normalize(focused.value),
          LOGIN_FOCUS_RING,
          cell + ' 的赢家是「' + focused.selector + '」→ ' + String(focused.value),
        );
        const idle = compute(rules, loginPath(theme, selected, false), 'box-shadow');
        assert.doesNotMatch(normalize(idle.value), /--ring/, label + ' · 未聚焦不应带焦点环：' + idle.selector);
      }
    }
  }
});
