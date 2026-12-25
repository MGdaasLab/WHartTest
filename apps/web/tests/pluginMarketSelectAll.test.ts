import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { PLUGIN_MARKET_I18N } from '../src/pages/plugin-market/PluginMarket.i18n.ts';

const marketDir = path.resolve(import.meta.dirname, '../src/pages/plugin-market');

function read(name: string): string {
  return fs.readFileSync(path.join(marketDir, name), 'utf8');
}

// WHTEST-1028 / WHTEST-1489：批量模式必须有「全选当前」入口，且复用既有 selectedIds 逻辑
// （全选 = 当前筛选结果；再点一次只取消当前可见项）。
test('plugin market restores select-all inside bulk mode (WHTEST-1028/1489)', () => {
  const parts = read('PluginMarket.parts.tsx');
  const page = read('PluginMarketPage.tsx');
  const css = read('PluginMarket.css');

  // 工具栏在「可批量处理 × 批量处理」时渲染全选复选框（非批量模式卡片不可选，不出全选）；
  // 批量入口对任一插件写能力（install / edit / delete）开放，见 PluginMarket.caps.ts。
  assert.match(parts, /\{canBulk && bulkMode \? \([\s\S]*?className="checkbox pmk-select-all"[\s\S]*?\) : null\}/);
  assert.match(parts, /checked=\{allSelected\}/);
  assert.match(parts, /disabled=\{total === 0\}/);
  assert.match(parts, /onChange=\{onToggleAll\}/);
  assert.match(parts, /aria-label=\{t\.selectAll\}/);

  // 页面接线：全选范围 = 当前筛选结果 items；再点一次只取消当前可见项。
  assert.match(page, /const allSelected = items\.length > 0 && items\.every\(\(item\) => selectedIds\.includes\(item\.marketId\)\);/);
  assert.match(page, /const toggleAll = \(\) => \{[\s\S]*?setSelectedIds\(items\.map\(\(item\) => item\.marketId\)\);[\s\S]*?\};/);
  assert.match(page, /const visible = new Set\(items\.map\(\(item\) => item\.marketId\)\);\s*setSelectedIds\(\(prev\) => prev\.filter\(\(id\) => !visible\.has\(id\)\)\);/);
  assert.match(page, /bulkMode=\{bulkMode\}\s*canBulk=\{canBulk\}\s*allSelected=\{allSelected\}\s*onToggleAll=\{toggleAll\}/);

  // 既有 bulk-mode 契约不破坏：退出批量清空选择、批量条仍按选中项出现。
  assert.match(page, /if \(bulkMode\) \{\s*setBulkMode\(false\);\s*setSelectedIds\(\[\]\);/);
  assert.match(page, /\{bulkMode && selectedItems\.length > 0 && canBulk \? \(/);

  // 样式与文案：全选布局规则回归，selectAll 文案重新被引用（不再是孤儿键）。
  assert.match(css, /\.pmk-select-all \{[^}]*white-space: nowrap;[^}]*\}/);
  assert.equal(PLUGIN_MARKET_I18N.zh.selectAll, '全选当前');
  assert.equal(PLUGIN_MARKET_I18N.en.selectAll, 'Select all');
});
