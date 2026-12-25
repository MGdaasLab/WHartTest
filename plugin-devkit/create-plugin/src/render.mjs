/**
 * 模板复制与占位符替换。
 *
 * 占位符约定(只在生成产物里出现替换结果,templates/ 内保持原样,便于与 devkit 源同步):
 *   __PLUGIN_ID__ __PLUGIN_NAME__ __PLUGIN_NAME_EN__ __PLUGIN_SLUG__ __PLUGIN_VERSION__
 * 另有两处语义替换:
 *   frontend/src/pages/example/hooks/useTasks.ts 的 USE_PLUGIN_BACKEND 开关(有后端时置 true)
 *   frontend/index.html 的 <title>
 */

import { existsSync, mkdirSync, readFileSync, cpSync, readdirSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

/** 复制目录(递归)。exclude 是目录/文件名集合,任一层命中即跳过。 */
export function copyDir(src, dest, exclude = new Set()) {
  mkdirSync(dest, { recursive: true });
  for (const entry of readdirSync(src)) {
    if (exclude.has(entry)) continue;
    const from = join(src, entry);
    const to = join(dest, entry);
    if (statSync(from).isDirectory()) {
      copyDir(from, to, exclude);
    } else {
      cpSync(from, to);
    }
  }
}

/** 对文件做占位符替换;文件不存在时静默跳过(可选部件,如 backend/)。 */
export function renderFile(filePath, replacements) {
  if (!existsSync(filePath)) return;
  let text = readFileSync(filePath, 'utf8');
  let touched = false;
  for (const [token, value] of Object.entries(replacements)) {
    if (text.includes(token)) {
      text = text.split(token).join(value);
      touched = true;
    }
  }
  if (touched) writeFileSync(filePath, text, 'utf8');
}
