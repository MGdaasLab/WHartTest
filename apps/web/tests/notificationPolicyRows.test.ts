/**
 * 通知策略表的行模型（PolicyTab.model.ts）：内置行在前、自定义行在后且各自保持传入顺序；
 * 「说明」列按内容区宽度出现（首帧未量到宽度按 0 处理、不出列）；插件事件的键形判别。
 * node:test + node:assert/strict：模型零运行时依赖（只 import 类型），可以脱离 React 直接跑。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  POLICY_COMPACT_WIDTH,
  POLICY_NOTE_COLUMN_WIDTH,
  buildPolicyRows,
  isPluginEvent,
  policyLayout,
  showsNoteColumn,
} from '../src/pages/notifications/PolicyTab.model.ts';
import type {
  NotificationPolicyItem,
  NotificationRule,
} from '../src/pages/notifications/Notifications.api.ts';

// 最小假数据：字段齐到能过类型检查就行，行模型只看 key / id 与数组的顺序。
const policyItem = (key: string): NotificationPolicyItem => ({
  key,
  group: 'g',
  label: { zh: key, en: key },
  self: { zh: key, en: key },
  subject: 'actor',
  enabled: true,
  rules: [],
});

const rule = (id: string): NotificationRule => ({
  id,
  name: id,
  enabled: true,
  events: [],
  channels: [],
  recipients: { mode: 'all', users: [], roles: [], orgs: [] },
  level: 'default',
  title: '',
  body: '',
  dedupeMinutes: 10,
  lastTriggeredAt: '',
  triggerCount: 0,
  createdAt: '',
  updatedAt: '',
});

test('内置行在前、自定义行在后，且各自保持传入顺序', () => {
  const rows = buildPolicyRows([policyItem('a'), policyItem('b')], [rule('r1'), rule('r2')]);
  assert.deepEqual(
    rows.map((row) => (row.kind === 'builtin' ? `builtin:${row.item.key}` : `custom:${row.rule.id}`)),
    ['builtin:a', 'builtin:b', 'custom:r1', 'custom:r2'],
  );
});

test('任一清单为空时另一类照常成行；两类都空则一行都没有', () => {
  assert.deepEqual(
    buildPolicyRows([policyItem('a')], []).map((row) => row.kind),
    ['builtin'],
  );
  assert.deepEqual(
    buildPolicyRows([], [rule('r1')]).map((row) => row.kind),
    ['custom'],
  );
  assert.deepEqual(buildPolicyRows([], []), []);
});

test('「说明」列在内容区 ≥ 1100px 时出现；1099 与首帧未量到的 0 都不出', () => {
  assert.equal(POLICY_NOTE_COLUMN_WIDTH, 1100);
  assert.equal(showsNoteColumn(1099), false);
  assert.equal(showsNoteColumn(1100), true);
  assert.equal(showsNoteColumn(0), false);
});

test('表格形态三档：0 / 799 窄、800 / 1099 中、1100 宽，与「说明」列的出现一致', () => {
  // 内容区不足 800px（比 1024×900 更窄的窗口）要用紧凑列宽：阈值与「说明」列的出现一致（WHTEST-1030）。
  assert.equal(POLICY_COMPACT_WIDTH, 800);
  assert.equal(policyLayout(0), 'compact');
  assert.equal(policyLayout(799), 'compact');
  assert.equal(policyLayout(800), 'medium');
  assert.equal(policyLayout(1099), 'medium');
  assert.equal(policyLayout(1100), 'wide');
  assert.equal(showsNoteColumn(799), false);
  assert.equal(showsNoteColumn(800), false);
});

test('插件事件的键是「<插件 id>/<事件键>」，静态事件的键是点分、不含斜杠', () => {
  assert.equal(isPluginEvent('project.archived'), false);
  assert.equal(isPluginEvent('com.wharttest.api-testing/run.finished'), true);
});
