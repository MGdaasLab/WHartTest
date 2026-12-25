/**
 * 变更集提交时间的 epoch 秒 → ISO（pages/project/shared/epoch.ts，零依赖）：对比详情的展开区
 * （提交表组件 VersionsPage.changesetTables.tsx）用它
 * （服务端原样给 Git 对象里的时间戳，是 epoch 秒；formatOperationTs 只认 ISO）。
 *
 * WHTEST-697：JS 的 Date 只表示得了 ±8.64e15 毫秒（epoch 秒 × 1000），越界是 Invalid Date——`new Date(秒 * 1000).toISOString()`
 * 抛 RangeError，宿主没有错误边界，React 整树卸载白屏；值还在变更集缓存里，刷新也回不来。这里锁的是：范围内照常给 ISO，
 * 越界与不是有限数的一律给空串、不抛。页面怎样接线只锁几条源码断言（各处都走这个函数，不再各写一个裸表达式）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { epochIso } from '../src/pages/project/shared/epoch.ts';

/** epoch 秒的量级上限：±8.64e12 秒 = ±8.64e15 毫秒，Date 能表示的最后一毫秒。 */
const RANGE_MAX = 8_640_000_000_000;

test('seconds within the Date range give ISO strings, up to both ends of the range', () => {
  assert.equal(epochIso(0), '1970-01-01T00:00:00.000Z');
  // 1970 年前的提交是负的 epoch 秒（服务端照常给负数）
  assert.equal(epochIso(-100), '1969-12-31T23:58:20.000Z');
  assert.equal(epochIso(1795140004), '2026-11-20T02:00:04.000Z');
  assert.equal(epochIso(RANGE_MAX), '+275760-09-13T00:00:00.000Z');
  assert.equal(epochIso(-RANGE_MAX), '-271821-04-20T00:00:00.000Z');
});

test('WHTEST-697: seconds outside the Date range give an empty string instead of throwing', () => {
  // 修之前是 new Date(seconds * 1000).toISOString()：这些值都是有限数，Number.isFinite 拦不住，toISOString 抛 RangeError
  const outside = [-9999999999999999999, 9999999999999999999, -(RANGE_MAX + 1), RANGE_MAX + 1, 2 ** 53, -(2 ** 53)];
  for (const seconds of outside) {
    assert.equal(epochIso(seconds), '', String(seconds));
  }
});

test('values that are not finite seconds give an empty string', () => {
  for (const seconds of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
    assert.equal(epochIso(seconds), '', String(seconds));
  }
});

test('the compare details table goes through epochIso, with no bare `new Date(...)` left', () => {
  const projectDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src/pages/project');
  const read = (...parts: string[]) => fs.readFileSync(path.join(projectDir, ...parts), 'utf8');
  // 提交表是共用的组件（对比详情的展开区经它渲染）：提交时间只在这一处格式化。
  const tables = read('versions', 'VersionsPage.changesetTables.tsx');
  assert.match(tables, /import \{ epochIso \} from '\.\.\/shared\/epoch';/, 'VersionsPage.changesetTables.tsx');
  assert.match(tables, /formatOperationTs\(epochIso\(commit\.authorTime\), dateFormat\)/, 'VersionsPage.changesetTables.tsx');
  assert.doesNotMatch(tables, /new Date\(/, 'VersionsPage.changesetTables.tsx');
  // 渲染提交表的调用方不再自己碰提交时间。
  const source = read('versions', 'VersionsPage.compareDetails.tsx');
  assert.doesNotMatch(source, /new Date\(/, 'VersionsPage.compareDetails.tsx');
  assert.doesNotMatch(source, /authorTime/, 'VersionsPage.compareDetails.tsx');
});
