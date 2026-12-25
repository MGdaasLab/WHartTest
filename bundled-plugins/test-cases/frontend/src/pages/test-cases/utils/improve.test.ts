import { describe, expect, it } from 'vitest';
import { countAppliedChanges } from './improve';
import type { TestCase } from '../../../types';

const base: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: '旧标题',
  module: '登录模块',
  priority: 'P1',
  status: 'pending',
  preconditions: '',
  steps: [{ action: '打开', expected: '看到' }],
  remark: '',
  tags: [],
  updatedAt: '2026-12-15T10:00:00Z',
};

describe('countAppliedChanges', () => {
  it('counts the fields the AI apply really changed', () => {
    expect(countAppliedChanges({ ...base, title: '新标题', remark: '补充' }, base)).toBe(2);
    expect(countAppliedChanges({ ...base }, base)).toBe(1);
    expect(countAppliedChanges(base, null)).toBe(1);
  });
});
