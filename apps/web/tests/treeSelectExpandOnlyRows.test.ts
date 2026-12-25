/**
 * 树形下拉（antd TreeSelect）里只展开的行（`selectable: false` 的分类 / 父级）必须看着可点。
 *
 * antd 自己把这类行画成禁用态；`_ant.scss` 在宿主、五个插件、脚手架与 create-plugin 模板里各有一份
 * 同款规则把它盖回普通行的样子（含悬停底色）。任何一份改回「占位灰字 / not-allowed / muted 底色」，
 * 那个包里的树形下拉分类行就「看着像不能点」——2026-12-21 一份批量样式提交曾把修好的规则盖回去。
 * 这里逐份钉住：规则在、内容一致，且没有任何树形下拉规则再把这类行画成禁用。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../..');

/** Every copy of the shared ant override: the host, the five bundled plugins, the scaffold and
 * the template create-plugin packages. */
const SHARED_ANT_SHEETS = [
  'apps/web/src/styles/_ant.scss',
  'bundled-plugins/api-testing/frontend/src/_ant.scss',
  'bundled-plugins/requirements/frontend/src/_ant.scss',
  'bundled-plugins/test-cases/frontend/src/_ant.scss',
  'bundled-plugins/ui-automation/frontend/src/_ant.scss',
  'bundled-plugins/voice-input/frontend/src/_ant.scss',
  'plugin-devkit/frontend-scaffold/src/_ant.scss',
  'plugin-devkit/create-plugin/templates/frontend/src/_ant.scss',
];

const EXPAND_ONLY_ROW =
  '.ant-select-tree .ant-select-tree-treenode-unselectable .ant-select-tree-node-content-wrapper';
const EXPAND_ONLY_ACTIVE_ROW =
  '.ant-select-tree .ant-select-tree-treenode-unselectable.ant-select-tree-treenode-active .ant-select-tree-node-content-wrapper';
const HOVER_BACKGROUND = 'var(--ant-control-item-bg-hover, var(--surface-hover))';

function extractBlock(css: string, selector: string): string {
  const start = css.indexOf(selector);
  assert.notEqual(start, -1, `Expected to find selector "${selector}"`);
  const braceOpen = css.indexOf('{', start);
  assert.notEqual(braceOpen, -1, `Expected opening brace for "${selector}"`);
  let depth = 0;
  for (let i = braceOpen; i < css.length; i += 1) {
    if (css[i] === '{') depth += 1;
    else if (css[i] === '}') {
      depth -= 1;
      if (depth === 0) return css.slice(start, i + 1);
    }
  }
  throw new Error(`Unclosed CSS block for "${selector}"`);
}

/** The top-level rules of a sheet whose selector line is about the tree-select, joined. */
function treeSelectRules(css: string): string {
  const lines: string[] = [];
  let inTreeSelectRule = false;
  for (const line of css.split(/\r?\n/)) {
    if (/^\S/.test(line)) inTreeSelectRule = /tree-select|select-tree/.test(line);
    if (inTreeSelectRule) lines.push(line);
  }
  return lines.join('\n');
}

for (const sheet of SHARED_ANT_SHEETS) {
  test(`${sheet}: expand-only tree-select rows read as clickable rows, not disabled ones`, () => {
    const css = fs.readFileSync(path.join(repoRoot, sheet), 'utf8');

    // The rule that undoes antd's disabled paint, hover feedback included.
    const row = extractBlock(css, EXPAND_ONLY_ROW);
    assert.match(row, /color:\s*inherit;/);
    assert.match(row, /cursor:\s*pointer;/);
    assert.match(row, /background:\s*transparent;/);
    assert.match(row, new RegExp(`&:hover\\s*\\{[^}]*background:\\s*${HOVER_BACKGROUND.replace(/[()$]/g, '\\$&')};`));
    const activeRow = extractBlock(css, EXPAND_ONLY_ACTIVE_ROW);
    assert.match(activeRow, new RegExp(`background:\\s*${HOVER_BACKGROUND.replace(/[()$]/g, '\\$&')};`));

    // Nothing in the sheet may paint such rows as disabled again.
    const treeSelect = treeSelectRules(css);
    assert.doesNotMatch(treeSelect, /not-allowed/);
    assert.doesNotMatch(treeSelect, /--text-ph/);
    assert.doesNotMatch(treeSelect, /--surface-muted/);
  });
}
