import { test } from 'node:test';
import assert from 'node:assert/strict';

import RS from '../bundled-plugins/requirements/frontend/src/pages/requirements/utils/reviewSort.js';

// WHTEST-1440 回归：评审报告的问题清单按「严重度 > 文档拆分后的模块顺序」排序；
// 同严重度内按模块顺序，定位不到模块的排在其严重度的最后，完全同级保持原有次序。

const MODULES = ['4.1 用户管理模块', '4.2 任务管理模块', '4.3 数据统计模块', '4.4 消息通知模块'];

test('severity outranks module order; module order breaks ties', () => {
  const issues = [
    { id: 'a', severity: 'high', location: '任务管理模块的列表查看（sec-8）' },
    { id: 'b', severity: 'low', location: '4.1.2 登录逻辑' },
    { id: 'c', severity: 'high', location: '4.4.1 消息中心' },
    { id: 'd', severity: 'medium', location: '数据导入（sec-54）' },
    { id: 'e', severity: 'high', location: '用户管理模块的会话超时（sec-5）' },
    { id: 'f', severity: 'medium', location: '全文（系统设计各模块）' },
  ];
  const sorted = RS.sortReviewIssues(issues, MODULES).map((i) => i.id);
  // high 组内按模块序：e（4.1 前缀 4.1.2 / 名称命中）→ a（4.2 名称命中）→ c（4.4.1 归入 4.4）；
  // 之后 medium（d/f 定位不到，保持原次序），最后 low（b）。
  assert.deepEqual(sorted, ['e', 'a', 'c', 'd', 'f', 'b']);
});

test('chapter-number prefixes nest sub-sections under their chapter module', () => {
  assert.equal(RS.moduleOrderOf('4.4.1 消息中心', MODULES), 3);
  assert.equal(RS.moduleOrderOf('4.1.2 登录逻辑', MODULES), 0);
  // 14.1 不能误配到 4.1（前缀前不允许再出现数字或点）
  assert.equal(RS.moduleOrderOf('14.1 归档策略', MODULES), Number.POSITIVE_INFINITY);
});

test('module name match works with or without the chapter number', () => {
  const issues = [
    { id: 'x', severity: 'medium', location: '消息通知模块的推送' },
    { id: 'y', severity: 'medium', location: '4.2 任务管理模块的到期提醒' },
    { id: 'z', severity: 'medium', location: 'sec-99 未收录章节' },
    { id: 'w', severity: 'medium', location: '登录逻辑' },
  ];
  const sorted = RS.sortReviewIssues(issues, MODULES).map((i) => i.id);
  // y（4.2）→ x（4.4 名称命中）→ z/w 定位不到，保持原相对次序
  assert.deepEqual(sorted, ['y', 'x', 'z', 'w']);
});

test('input array is untouched and empty module lists degrade to severity-only ordering', () => {
  const issues = [
    { id: '1', severity: 'low', location: 'a' },
    { id: '2', severity: 'high', location: 'b' },
    { id: '3', severity: 'medium', location: 'c' },
  ];
  const sorted = RS.sortReviewIssues(issues, []).map((i) => i.id);
  assert.deepEqual(sorted, ['2', '3', '1']);
  assert.equal(issues[0].id, '1', '原数组不被改动');
});
