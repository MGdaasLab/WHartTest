import { describe, expect, it } from 'vitest';
import {
  filterPickCases,
  movePickedCase,
  orderIndexOf,
  removePickedCase,
  sortCasesByCode,
  togglePickedCase,
} from './shared';

const POOL = [
  { id: 'c3', code: 'UIC-0003', name: '退出登录' },
  { id: 'c1', code: 'UIC-0001', name: '登录成功并进入工作台' },
  { id: 'c10', code: 'UIC-0010', name: '登录页密码错误提示' },
  { id: 'c2', code: 'UIC-0002', name: '修改手机号' },
];

describe('suites shared helpers (统一列表纯函数)', () => {
  it('sortCasesByCode sorts numerically by code without mutating the input', () => {
    const out = sortCasesByCode(POOL);
    expect(out.map((c) => c.code)).toEqual(['UIC-0001', 'UIC-0002', 'UIC-0003', 'UIC-0010']);
    expect(POOL.map((c) => c.code)).toEqual(['UIC-0003', 'UIC-0001', 'UIC-0010', 'UIC-0002']);
  });

  it('filterPickCases matches code or name case-insensitively and returns everything on blank', () => {
    expect(filterPickCases(POOL, ' 0010 ').map((c) => c.id)).toEqual(['c10']);
    // 过滤保持入参顺序（排序由 sortCasesByCode 单独负责，组合调用方先排序后过滤）
    expect(filterPickCases(POOL, '登录').map((c) => c.id)).toEqual(['c3', 'c1', 'c10']);
    expect(filterPickCases(POOL, 'uic-0002').map((c) => c.id)).toEqual(['c2']);
    expect(filterPickCases(POOL, '')).toHaveLength(4);
  });

  it('togglePickedCase appends in check order, ignores duplicates, and removes on uncheck', () => {
    let picked = togglePickedCase([], 'c3', true);
    picked = togglePickedCase(picked, 'c1', true);
    picked = togglePickedCase(picked, 'c2', true);
    expect(picked).toEqual(['c3', 'c1', 'c2']);
    expect(togglePickedCase(picked, 'c1', true)).toEqual(['c3', 'c1', 'c2']);
    expect(togglePickedCase(picked, 'c1', false)).toEqual(['c3', 'c2']);
  });

  it('movePickedCase swaps neighbours inside the selected array and ignores out-of-range', () => {
    const picked = ['c1', 'c10', 'c2'];
    expect(movePickedCase(picked, 1, 'down')).toEqual(['c1', 'c2', 'c10']);
    expect(movePickedCase(picked, 0, 'up')).toEqual(['c1', 'c10', 'c2']);
    expect(movePickedCase(picked, 2, 'down')).toEqual(['c1', 'c10', 'c2']);
    expect(picked).toEqual(['c1', 'c10', 'c2']);
  });

  it('removePickedCase splices by index so later order numbers shift forward', () => {
    expect(removePickedCase(['c3', 'c1', 'c2'], 1)).toEqual(['c3', 'c2']);
    expect(removePickedCase(['c1'], 5)).toEqual(['c1']);
  });

  it('orderIndexOf resolves the execution order slot of a picked case', () => {
    const picked = ['c3', 'c1'];
    expect(orderIndexOf(picked, 'c1')).toBe(1);
    expect(orderIndexOf(picked, 'c2')).toBe(-1);
  });
});