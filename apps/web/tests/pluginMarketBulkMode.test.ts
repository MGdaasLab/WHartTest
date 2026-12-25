import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const marketDir = path.resolve(import.meta.dirname, '../src/pages/plugin-market');

function read(name: string): string {
  return fs.readFileSync(path.join(marketDir, name), 'utf8');
}

// WHTEST-1518 / WHTEST-1553：进入批量处理只亮出卡片复选与批量条，不得自动全选当前筛选结果——
// 默认全选把「启停 / 卸载」这类批量写操作直接顶到一步之遥，放大误操作面；全选走「全选当前」入口（见 pluginMarketSelectAll.test.ts）。
test('plugin market bulk mode enters with empty selection and exits clear (WHTEST-1518/1553)', () => {
  const page = read('PluginMarketPage.tsx');
  const parts = read('PluginMarket.parts.tsx');

  // 进入分支只 setBulkMode(true)：不得出现「进入即全选」的连线。
  assert.match(page, /if \(bulkMode\) \{\s*setBulkMode\(false\);\s*setSelectedIds\(\[\]\);\s*\} else \{\s*setBulkMode\(true\);\s*\}\s*\};/);
  assert.doesNotMatch(page, /setBulkMode\(true\);\s*setSelectedIds\(items\.map/);

  // 批量模式仍显示卡片复选与批量条；退出时清空选择。
  assert.match(parts, /\{canBulk && bulkMode \? \(\s*<label\s+className="pmk-card-select"/);
  assert.match(page, /\{bulkMode && selectedItems\.length > 0 && canBulk \? \(/);
  assert.match(page, /if \(bulkMode\) \{\s*setBulkMode\(false\);\s*setSelectedIds\(\[\]\);/);
});
