/**
 * 模板同步:把 devkit 里的模板源收进本包的 templates/。
 *
 * 单一事实源是 devkit 仓库:
 *   ../frontend-scaffold → templates/frontend(剔除 README.md 与 plugin.template.yaml:
 *     前者是 devkit 自己的开发说明,后者由 CLI 按选配装配成 wharttest.plugin.yaml)
 *   ../backend-template  → templates/backend(整目录)
 *
 * templates/ 随包提交进 git;tests/test_plugin_scaffold_consistency.py 会比对两边,
 * 忘了同步会直接红。改完模板源后跑 `npm run sync` 再提交。
 */

import { rmSync, existsSync, statSync, readdirSync, readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const packageRoot = dirname(dirname(fileURLToPath(import.meta.url)));
const devkitRoot = dirname(packageRoot);
const templatesDir = join(packageRoot, 'templates');

const FRONTEND_EXCLUDES = new Set(['README.md', 'plugin.template.yaml', 'node_modules', 'dist', '.git']);
const BACKEND_EXCLUDES = new Set(['node_modules', '.venv', '__pycache__', '.pytest_cache', '.ruff_cache']);

function copyTree(src, dest, excludes, prefix = '') {
  mkdirSync(dest, { recursive: true });
  let copied = 0;
  for (const entry of readdirSync(src)) {
    if (excludes.has(entry)) continue;
    const from = join(src, entry);
    const to = join(dest, entry);
    const rel = prefix ? `${prefix}/${entry}` : entry;
    if (statSync(from).isDirectory()) {
      copied += copyTree(from, to, excludes, rel);
    } else {
      // 仓库统一存 LF;本机 checkout 的源文件可能是 CRLF,拷贝时归一化,避免整文件行尾翻转。
      writeFileSync(to, readFileSync(from, 'utf8').replace(/\r\n/g, '\n'));
      copied += 1;
    }
  }
  return copied;
}

function countTree(dir) {
  let total = 0;
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    total += statSync(full).isDirectory() ? countTree(full) : 1;
  }
  return total;
}

if (!existsSync(join(devkitRoot, 'frontend-scaffold'))) {
  console.error('找不到 ../frontend-scaffold;请在本包内执行(npm run sync)。');
  process.exit(1);
}

rmSync(join(templatesDir, 'frontend'), { recursive: true, force: true });
rmSync(join(templatesDir, 'backend'), { recursive: true, force: true });

const frontendCount = copyTree(join(devkitRoot, 'frontend-scaffold'), join(templatesDir, 'frontend'), FRONTEND_EXCLUDES);
const backendCount = copyTree(join(devkitRoot, 'backend-template'), join(templatesDir, 'backend'), BACKEND_EXCLUDES);

console.log(`frontend: ${frontendCount} 个文件`);
console.log(`backend:  ${backendCount} 个文件`);
console.log(`templates 合计: ${countTree(templatesDir)} 个文件(含根文档)`);
