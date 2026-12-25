/**
 * 回归（J1dwnddM7m5CYWEg）：项目管理页项目卡归档状态标签曾用未定义的 status--error，
 * 丢失统一红色语义样式（正确档位是 status--danger）。锁定「项目管理页使用的
 * status--X 语义类必须在 _theme.scss 有定义」，防止再出现悬空 Token。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webDir = path.resolve(__dirname, '..');

const definedTokens = new Set(
  Array.from(
    fs.readFileSync(path.join(webDir, 'src/styles/_theme.scss'), 'utf8').matchAll(
      /\.status--([a-z][a-z0-9-]*)/g,
    ),
    (match) => match[1],
  ),
);

const usedTokens = new Set<string>();
const pageDir = path.join(webDir, 'src/pages/projects');
for (const entry of fs.readdirSync(pageDir, { recursive: true, withFileTypes: true })) {
  if (!entry.isFile() || !/\.(ts|tsx)$/.test(entry.name)) continue;
  const text = fs.readFileSync(path.join(entry.parentPath, entry.name), 'utf8');
  for (const match of text.matchAll(/(?<![A-Za-z0-9_-])status--([a-z][a-z0-9-]*)/g)) {
    usedTokens.add(match[1]);
  }
}

test('项目管理页的 status--X 语义类都必须在 _theme.scss 有定义', () => {
  assert.ok(definedTokens.has('danger'), '_theme.scss 必须定义 .status--danger（红色语义档）');
  const unknown = [...usedTokens].filter((token) => !definedTokens.has(token));
  assert.deepEqual(unknown, [], `未定义的 status-- Token: ${unknown.join(', ')}`);
  assert.ok(usedTokens.has('danger'), '归档状态标签应使用红色语义档 status--danger');
});
