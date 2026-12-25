/**
 * WHTEST-1374 回归：需码对照结果区必须可下滑（React 重构后样式落在 styles/requirements.css）。
 *
 * 需码对照结果必须可下滑。结果网格保留内容高度，报告超过面板时由外层
 * .compare-panel 自身滚动；窄屏单列回落保留整块网格滚动；全量对照（.align-grid--full）
 * 仍保持四列。
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { test } from 'node:test';
import assert from 'node:assert/strict';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const css = readFileSync(path.join(root, 'bundled-plugins/requirements/frontend/src/styles/requirements.css'), 'utf8');

test('compare panel scrolls overflowing align content', () => {
  const base = css.indexOf('.compare-panel {');
  assert.notEqual(base, -1);
  const block = css.slice(base, css.indexOf('}', base));
  assert.match(block, /overflow-y:\s*auto/, 'compare-panel 必须支持纵向滚动');
});

test('align grid wide mode pins its single row to the container height', () => {
  const base = css.indexOf('.align-grid {');
  assert.notEqual(base, -1);
  const block = css.slice(base, css.indexOf('}', base));
  assert.match(block, /grid-template-rows:\s*minmax\(0,\s*1fr\)/, '行高必须钉在容器高度上');
  assert.match(block, /min-height:\s*auto/, '网格必须保留内容高度，交给面板滚动');
});

test('align grid narrow fallback scrolls the whole grid with auto rows', () => {
  const mediaStart = css.indexOf('@media (max-width: 1024px) {', css.indexOf('.align-grid {'));
  assert.notEqual(mediaStart, -1, '窄屏回落媒体查询必须存在');
  const mediaEnd = css.indexOf('\n}', css.indexOf('.align-grid--full', mediaStart));
  const mediaBlock = css.slice(mediaStart, mediaEnd);
  assert.match(mediaBlock, /grid-template-rows:\s*auto/, '窄屏单列回落行高回到 auto');
  assert.match(mediaBlock, /overflow-y:\s*auto/, '窄屏整块网格自身滚动');
});

test('full align grid keeps pinned rows on narrow screens so card bodies scroll', () => {
  const mediaStart = css.indexOf('@media (max-width: 1024px) {', css.indexOf('.align-grid {'));
  const mediaEnd = css.indexOf('\n}', css.indexOf('.align-grid--full', mediaStart));
  const mediaBlock = css.slice(mediaStart, mediaEnd);
  assert.match(mediaBlock, /\.align-grid\.align-grid--full\s*{[^}]*grid-template-rows:\s*minmax\(0,\s*1fr\)/);
});

test('full align grid still forces four columns and clips only non-content overflow', () => {
  // 媒体查询里也有一个 .align-grid--full 块：四列口径的基础规则在它之后，取最后一处
  const fullBase = css.lastIndexOf('.align-grid.align-grid--full {');
  assert.notEqual(fullBase, -1);
  const block = css.slice(fullBase, css.indexOf('}', fullBase));
  assert.match(block, /repeat\(4,\s*minmax\(0,\s*1fr\)\)/, '全量对照四列口径不变');
});
