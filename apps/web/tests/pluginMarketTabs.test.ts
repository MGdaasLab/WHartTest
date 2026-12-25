import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function readMarketFile(relPath: string): string {
  return fs.readFileSync(path.join(__dirname, '../src/pages/plugin-market', relPath), 'utf8');
}

test('plugin market view tabs use the project management Segmented pattern', () => {
  const parts = readMarketFile('PluginMarket.parts.tsx');
  const css = readMarketFile('PluginMarket.css');
  // 计数徽标的样式统一在全局 .segmented-count（styles/_common.scss），模块前缀类只是挂钩防丢。
  const common = fs.readFileSync(path.join(__dirname, '../src/styles/_common.scss'), 'utf8');

  assert.ok(parts.includes('<Segmented<MarketView>'));
  assert.ok(parts.includes('className="pmk-segmented"'));
  assert.ok(parts.includes('value={view}'));
  assert.ok(parts.includes('className="segmented-count pmk-seg-cnt"'));
  assert.ok(parts.includes('onChange={(next) => onView(next)}'));
  assert.ok(!parts.includes('<Tabs'));

  assert.match(css, /\.pmk-segmented\.ant-segmented\s*\{[^}]*flex:\s*0 0 auto;[^}]*\}/);
  assert.match(common, /\.segmented-count\s*\{[^}]*font-variant-numeric:\s*tabular-nums;[^}]*\}/);
  assert.ok(!css.includes('.pmk-tabs .seg.active'));
});