#!/usr/bin/env node
/**
 * check-antd-rules.mjs —— AntDesign.md 规范的机器检查（防回退护栏）
 *
 * 用法：
 *   全量检查（本地体检）：  node scripts/check-antd-rules.mjs
 *   只查指定文件（CI 用）： node scripts/check-antd-rules.mjs <file1> <file2> ...
 *     CI 里配合 git diff 只传本次变更的文件，存量违规不拦、新增违规必拦。
 *
 * 检查项（对应 AntDesign.md §1 硬性禁止）：
 *   1. 原生标签：<button / <input / <select / <table / <dialog
 *   2. 硬编码颜色：hex 色值（Token 事实源与 antd 覆盖文件除外）
 *   3. 旧 Token 名：--text、--text-secondary、--text-tertiary、--apple-text-*
 *   4. 静态 message：从 antd 直接 import message
 * 违规时退出码 1。
 */
import { readdirSync, readFileSync, statSync, existsSync } from 'node:fs';
import { join, relative, sep, resolve } from 'node:path';

const ROOT = 'apps/web/src';

// 例外清单：Token 定义与 antd 全局覆盖文件允许出现色值
const EXCLUDED_FILES = [
  'styles/_theme.scss',
  'styles/_ant.scss',
  'styles/_common.scss',
];

const CHECKS = [
  {
    name: '原生标签（§1.1）',
    exts: ['.tsx'],
    pattern: /<(button|input|select|table|dialog)[\s>]/g,
  },
  {
    name: '硬编码 hex 颜色（§1.2）',
    exts: ['.tsx', '.scss'],
    pattern: /#[0-9a-fA-F]{6}\b/g,
  },
  {
    name: '旧 Token 名（§3.3）',
    exts: ['.tsx', '.scss'],
    pattern: /var\(\s*--(?:text|text-secondary|text-tertiary|apple-text-[a-z]+)\s*\)/g,
  },
  {
    name: '静态 message 导入（§1.5）',
    exts: ['.tsx', '.ts'],
    pattern: /import\s*\{[^}]*\bmessage\b[^}]*\}\s*from\s*['"]antd['"]/g,
  },
];

// 注释行跳过，避免误报
const isComment = (line) => {
  const t = line.trim();
  return t.startsWith('//') || t.startsWith('*') || t.startsWith('/*');
};

function* walk(dir) {
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) yield* walk(full);
    else yield full;
  }
}

const args = process.argv.slice(2);
let files;
if (args.length) {
  files = args
    .map((f) => resolve(f))
    .filter((f) => existsSync(f) && statSync(f).isFile());
  console.log(`增量模式：检查 ${files.length} 个指定文件`);
} else {
  files = [...walk(ROOT)];
}

const violations = [];
for (const file of files) {
  const relFromRoot = relative(ROOT, file).replaceAll(sep, '/');
  if (relFromRoot.startsWith('..')) continue; // 不在 apps/web/src 内
  if (EXCLUDED_FILES.includes(relFromRoot.replaceAll(sep, '/'))) continue;
  const ext = ['.tsx', '.ts', '.scss'].find((e) => file.endsWith(e));
  if (!ext) continue;
  const lines = readFileSync(file, 'utf8').split('\n');
  for (const check of CHECKS) {
    if (!check.exts.includes(ext)) continue;
    lines.forEach((line, i) => {
      if (!isComment(line) && check.pattern.test(line)) {
        violations.push(`${relFromRoot}:${i + 1}  [${check.name}]  ${line.trim().slice(0, 120)}`);
      }
      check.pattern.lastIndex = 0;
    });
  }
}

if (violations.length) {
  console.error(`\n❌ 发现 ${violations.length} 处 AntDesign.md 规范违规：\n`);
  for (const v of violations) console.error(`  ${v}`);
  console.error('\n修复方式见根目录 AntDesign.md。禁止回退他人已迁移的代码（§9）。');
  process.exit(1);
} else {
  console.log('✅ AntDesign.md 规范检查通过');
}