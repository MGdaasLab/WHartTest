#!/usr/bin/env node
/**
 * 全项目字号 / 文字颜色规范存量摸底脚本（规范主出处：根目录 AntDesign.md）。
 *
 * 只做普查、不改任何样式：扫描 apps/web/src 下的样式与组件源码，输出
 * 1) font-size 字号普查（对照新规范字阶 / 旧半像素密度档 / 阶梯外离群值）；
 * 2) 文字颜色令牌使用普查（新 --text-1..5/ph 与存量 --text/-secondary/-tertiary）；
 * 3) 组件代码字面色值普查（D31：色值字面量只允许在 _theme.scss / theme.json）；
 * 4) 全局字体栈与规范比对。
 *
 * 用法：
 *   node apps/web/scripts/typography-audit.mjs                # 输出 markdown 到 stdout
 *   node apps/web/scripts/typography-audit.mjs --write <doc>  # 回写文档中 <!-- typography-audit:start --> 区段
 *
 * 零依赖，Node >= 20。
 */
import { readFileSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(here, '..');
const srcRoot = path.join(webRoot, 'src');
const SCAN_EXT = new Set(['.scss', '.css', '.tsx', '.ts']);

/** 新规范字阶（AntDesign.md 一.2）：22/16/14/13/12/10.5。 */
const SPEC_LADDER = [22, 16, 14, 13, 12, 10.5];
/** 旧规范的半像素密度档：已按最近档归一（2026-12-12 裁决，第一批已执行），不再是合法迁移档；
 *  命中即存量残留，分类单独标出便于追踪清零。 */
const LEGACY_TIERS = [9.5, 11.5, 12.5, 13.5];
/** 文字颜色令牌：新规范 6 枚 + 存量 3 枚别名。 */
const TEXT_TOKENS = [
  '--text-1', '--text-2', '--text-3', '--text-4', '--text-5', '--text-ph',
  '--text', '--text-secondary', '--text-tertiary',
];
/** 字面色值的唯一豁免文件（D31）。 */
const COLOR_LITERAL_ALLOWED = new Set(['src/styles/_theme.scss']);

function* walk(dir) {
  for (const name of readdirSync(dir)) {
    const full = path.join(dir, name);
    const st = statSync(full);
    if (st.isDirectory()) yield* walk(full);
    else yield full;
  }
}

const files = [...walk(srcRoot)].filter((f) => SCAN_EXT.has(path.extname(f)));
const rel = (f) => path.relative(webRoot, f).split(path.sep).join('/');

/** @type {Map<number, {count:number, files:Set<string>}>} */
const fontSizes = new Map();
const tokenUsage = new Map(TEXT_TOKENS.map((t) => [t, 0]));
/** @type {Map<string, number>} file -> literal count */
const colorLiterals = new Map();
let fontStackOk = false;

const FONT_SIZE_RE = /font-size:\s*([0-9]+(?:\.[0-9]+)?)px\b/g;
const HEX_RE = /#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)/g;
// 长令牌在前，避免 --text 抢先匹配 --text-1 / --text-secondary 的前缀；
// var( --token ) 与带兜底的 var( --token, fallback )（兜底至多一层嵌套括号）都计入令牌引用。
const TOKEN_RE = new RegExp(
  'var\\((' +
    [...TEXT_TOKENS].sort((a, b) => b.length - a.length).map((t) => t.replace(/-/g, '\\-')).join('|') +
  ')(?:\\s*,[^()]*(?:\\([^()]*\\))?[^()]*)?\\)',
  'g',
);

/**
 * 剔除行注释、块注释与字符串（单引号 / 双引号 / 模板字面量）内容，避免注释里的示例色值与
 * 字符串中的文案（如「#00ADFC 已作废」注记）被误计为字面色值。
 * 逐字符扫描并按原位置回填空格，行号与列位保持不变。
 */
function stripCommentsAndStrings(src) {
  let out = '';
  let i = 0;
  let mode = 'code'; // code | line | block | squote | dquote | template
  while (i < src.length) {
    const c = src[i];
    const c2 = src.slice(i, i + 2);
    if (mode === 'code') {
      if (c2 === '//') { mode = 'line'; out += '  '; i += 2; continue; }
      if (c2 === '/*') { mode = 'block'; out += '  '; i += 2; continue; }
      if (c === "'") { mode = 'squote'; out += ' '; i += 1; continue; }
      if (c === '"') { mode = 'dquote'; out += ' '; i += 1; continue; }
      if (c === '`') { mode = 'template'; out += ' '; i += 1; continue; }
      out += c; i += 1; continue;
    }
    if (mode === 'line') {
      if (c === '\n' || c === '\r') { mode = 'code'; out += c; } else { out += ' '; }
      i += 1; continue;
    }
    if (mode === 'block') {
      if (c2 === '*/') { mode = 'code'; out += '  '; i += 2; continue; }
      out += c === '\n' ? '\n' : ' '; i += 1; continue;
    }
    const close = mode === 'squote' ? "'" : mode === 'dquote' ? '"' : '`';
    if (c === '\\') { out += '  '; i += 2; continue; }
    if (c === close) { mode = 'code'; out += ' '; i += 1; continue; }
    out += c === '\n' ? '\n' : ' '; i += 1;
  }
  return out;
}

for (const file of files) {
  const text = readFileSync(file, 'utf8');
  const r = rel(file);

  for (const m of text.matchAll(FONT_SIZE_RE)) {
    const v = Number(m[1]);
    const bucket = fontSizes.get(v) ?? { count: 0, files: new Set() };
    bucket.count += 1;
    bucket.files.add(r);
    fontSizes.set(v, bucket);
  }
  for (const m of text.matchAll(TOKEN_RE)) {
    const token = m[1];
    tokenUsage.set(token, (tokenUsage.get(token) ?? 0) + 1);
  }
  if (!COLOR_LITERAL_ALLOWED.has(r)) {
    const hits = stripCommentsAndStrings(text).match(HEX_RE);
    if (hits && hits.length > 0) colorLiterals.set(r, hits.length);
  }
  if (path.basename(file) === '_theme.scss') {
    const stack = text.match(/--apple-font-ui:\s*([\s\S]*?);/);
    fontStackOk = Boolean(
      stack &&
      stack[1].replace(/\s+/g, ' ').includes('"Source Han Sans CN", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif'),
    );
  }
}

function classify(value) {
  if (SPEC_LADDER.includes(value)) return '规范字阶 ✓';
  if (LEGACY_TIERS.includes(value)) return '半像素档残留（已按最近档归一，第一批已执行）';
  return '阶梯外（待裁决 / 合规）';
}

function printUsage() {
  console.error('用法：node typography-audit.mjs                # 输出 markdown 到 stdout');
  console.error('      node typography-audit.mjs --write <docPath>  # 回写文档中的 audit 区段（需给文档路径）');
  console.error('示例：node apps/web/scripts/typography-audit.mjs');
}

const md = [];
md.push('<!-- typography-audit:start -->');
md.push('> 本节由 `apps/web/scripts/typography-audit.mjs` 自动生成（只普查、不改样式）；');
md.push('> 重跑：`node apps/web/scripts/typography-audit.mjs`。');
md.push('> 分类口径：「规范字阶 ✓」= 新规范 §2 允许值；「半像素档残留」= 9.5/11.5/12.5/13.5px——已按最近档归一（第一批已执行），命中即存量待清零；「阶梯外」= 需逐项裁决后再合规（QuickChatWidget.css:509 系统徽标 12px 为规范档正确态，不属于任何例外）。');
md.push('');
md.push('### A. 字号普查（font-size: Npx，`apps/web/src`）');
md.push('');
md.push('| font-size | 处数 | 文件数 | 分类 |');
md.push('|---|---:|---:|---|');
for (const v of [...fontSizes.keys()].sort((a, b) => a - b)) {
  const bucket = fontSizes.get(v);
  md.push(`| ${v}px | ${bucket.count} | ${bucket.files.size} | ${classify(v)} |`);
}
md.push('');
md.push('### B. 文字颜色令牌使用普查（var(–token) 引用处数，`apps/web/src`）');
md.push('');
md.push('| 令牌 | 处数 | 语义（新规范） |');
md.push('|---|---:|---|');
const semantics = {
  '--text-1': '标题 / 表格主内容 / 导航 / 输入值',
  '--text-2': '常规正文 / 状态文本',
  '--text-3': '表格单元格文本',
  '--text-4': '页面描述 / 面包屑 / 次要信息',
  '--text-5': '表头 / 字段标签 / 提示 / 分页',
  '--text-ph': '占位符 / 禁用态',
  '--text': '存量别名（对应 text-1，分批切换）',
  '--text-secondary': '存量别名（对应 text-2，分批切换）',
  '--text-tertiary': '存量别名（对应 text-4 / text-5，分批切换）',
};
for (const token of TEXT_TOKENS) {
  md.push(`| \`${token}\` | ${tokenUsage.get(token) ?? 0} | ${semantics[token]} |`);
}
md.push('');
md.push('### C. 组件代码字面色值普查（D31：只允许 `styles/_theme.scss` / `theme/theme.json`）');
md.push('');
const literalFiles = [...colorLiterals.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
md.push(`含字面色值的文件：${literalFiles.length} 个，合计 ${literalFiles.reduce((s, [, n]) => s + n, 0)} 处。`);
md.push('');
md.push('| 文件（按处数降序，前 15） | 处数 |');
md.push('|---|---:|');
for (const [file, n] of literalFiles.slice(0, 15)) md.push(`| ${file} | ${n} |`);
md.push('');
md.push('### D. 全局字体栈比对（`--font-ui` ← `--apple-font-ui`）');
md.push('');
md.push(`规范栈（"Source Han Sans CN", "Noto Sans SC", "PingFang SC", "Microsoft YaHei", sans-serif）：${fontStackOk ? '一致 ✓' : '不一致 ✗（需人工核对 _theme.scss）'}`);
md.push('<!-- typography-audit:end -->');

const report = md.join('\n');
const writeIndex = process.argv.indexOf('--write');
if (writeIndex > 0) {
  const docArg = process.argv[writeIndex + 1];
  if (!docArg || docArg.startsWith('-')) {
    printUsage();
    process.exit(1);
  }
  const docPath = path.resolve(process.cwd(), docArg);
  let doc;
  try {
    doc = readFileSync(docPath, 'utf8');
  } catch {
    console.error('无法读取文档：' + docPath);
    printUsage();
    process.exit(1);
  }
  const start = doc.indexOf('<!-- typography-audit:start -->');
  const end = doc.indexOf('<!-- typography-audit:end -->');
  if (start < 0 || end < 0) {
    console.error('audit markers not found in ' + docPath);
    process.exit(1);
  }
  const next = doc.slice(0, start) + report + doc.slice(end + '<!-- typography-audit:end -->'.length);
  writeFileSync(docPath, next);
  console.log('audit section rewritten: ' + docPath);
} else {
  console.log(report);
}

