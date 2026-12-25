import { describe, expect, it } from 'vitest';
import {
  caseContentFingerprint,
  diffSteps,
  diffText,
  formatStepText,
  isSuggestionNoop,
  suggestionBeforeValue,
} from './improveDiff';
import type { CaseStep, TestCase } from '../../../types';

function joined(tokens: { text: string }[]): string {
  return tokens.map((token) => token.text).join('');
}

const caseItem: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: '旧标题',
  module: '登录模块',
  priority: 'P1',
  status: 'pending',
  preconditions: '有账号',
  steps: [{ action: '打开登录页', expected: '显示表单' }],
  remark: '',
  tags: [],
  updatedAt: '2026-12-15T10:00:00Z',
};

describe('diffText', () => {
  it('returns identical content unchanged', () => {
    const diff = diffText('旧标题', '旧标题');
    expect(diff.changed).toBe(false);
    expect(joined(diff.before)).toBe('旧标题');
    expect(joined(diff.after)).toBe('旧标题');
  });

  it('highlights removed and inserted tokens while preserving the full text on each side', () => {
    const diff = diffText('旧标题', '标题更清晰');
    expect(diff.changed).toBe(true);
    expect(joined(diff.before)).toBe('旧标题');
    expect(joined(diff.after)).toBe('标题更清晰');
    expect(diff.before.filter((t) => t.kind === 'del').map((t) => t.text).join('')).toBe('旧');
    expect(diff.after.filter((t) => t.kind === 'ins').map((t) => t.text).join('')).toBe('更清晰');
  });

  it('handles an empty side', () => {
    const diff = diffText('', '补充前置条件');
    expect(diff.before).toEqual([]);
    expect(joined(diff.after)).toBe('补充前置条件');
    expect(diff.after.every((token) => token.kind === 'ins')).toBe(true);
  });
});

describe('diffSteps', () => {
  const oldSteps: CaseStep[] = [
    { action: '打开登录页', expected: '显示表单' },
    { action: '输入账号密码', expected: '登录成功' },
  ];

  it('pairs a changed step as one modified row and keeps unchanged steps single', () => {
    const newSteps: CaseStep[] = [
      { action: '打开登录页', expected: '显示表单' },
      { action: '输入账号密码', expected: '跳转到首页' },
      { action: '点击退出', expected: '回到登录页' },
    ];
    const rows = diffSteps(oldSteps, newSteps);
    expect(rows.map((row) => row.kind)).toEqual(['same', 'modified', 'added']);
    const modified = rows[1];
    expect(modified.kind).toBe('modified');
    if (modified.kind === 'modified') {
      expect(modified.beforeIndex).toBe(2);
      expect(modified.afterIndex).toBe(2);
      expect(joined(modified.beforeText)).toBe('输入账号密码 → 登录成功');
      expect(joined(modified.afterText)).toBe('输入账号密码 → 跳转到首页');
      expect(modified.afterText.some((token) => token.kind === 'ins')).toBe(true);
    }
    const added = rows[2];
    expect(added.kind).toBe('added');
    if (added.kind === 'added') {
      expect(added.afterIndex).toBe(3);
      expect(formatStepText(added.step)).toBe('点击退出 → 回到登录页');
    }
  });

  it('reports removed steps', () => {
    const rows = diffSteps(oldSteps, [oldSteps[0]]);
    expect(rows.map((row) => row.kind)).toEqual(['same', 'removed']);
    const removed = rows[1];
    if (removed.kind === 'removed') expect(removed.beforeIndex).toBe(2);
  });
});

describe('suggestion helpers', () => {
  it('reads the current value for each field', () => {
    expect(suggestionBeforeValue(caseItem, 'title')).toBe('旧标题');
    expect(suggestionBeforeValue(caseItem, 'priority')).toBe('P1');
    expect(suggestionBeforeValue(caseItem, 'preconditions')).toBe('有账号');
    expect(suggestionBeforeValue(caseItem, 'remark')).toBe('');
    expect(suggestionBeforeValue(caseItem, 'steps')).toEqual(caseItem.steps);
    expect(suggestionBeforeValue(null, 'title')).toBe('');
  });

  it('treats trims, priority case and step numbering as unchanged', () => {
    expect(isSuggestionNoop('title', '旧标题', ' 旧标题 ')).toBe(true);
    expect(isSuggestionNoop('priority', 'P1', 'p1')).toBe(true);
    expect(isSuggestionNoop('title', '旧标题', '新标题')).toBe(false);
    expect(isSuggestionNoop(
      'steps',
      [{ no: 1, action: '打开', expected: '看到' }],
      [{ no: 9, action: '打开 ', expected: '看到' }],
    )).toBe(true);
    expect(isSuggestionNoop(
      'steps',
      [{ action: '打开', expected: '看到' }],
      [{ action: '打开', expected: '看到页面' }],
    )).toBe(false);
  });

  it('fingerprints the improvable content only', () => {
    const base = caseContentFingerprint(caseItem);
    expect(caseContentFingerprint({ ...caseItem, remark: '' })).toBe(base);
    expect(caseContentFingerprint({ ...caseItem, status: 'approved' })).toBe(base);
    expect(caseContentFingerprint({ ...caseItem, title: '新标题' })).not.toBe(base);
    expect(caseContentFingerprint({ ...caseItem, steps: [{ action: '打开登录页', expected: '看到首页' }] })).not.toBe(base);
  });
});
