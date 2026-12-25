import { describe, expect, it } from 'vitest';
import { getCopy } from '../../../i18n';
import { SUITES_SLICE_COPY } from './i18n';

type AnyCopy = Record<string, unknown>;

function assertPaired(zh: AnyCopy, en: AnyCopy, keys: string[]) {
  for (const key of keys) {
    expect(key in zh, `zh 缺少 ${key}`).toBe(true);
    expect(key in en, `en 缺少 ${key}`).toBe(true);
    expect(typeof zh[key], `${key} 类型必须成对`).toBe(typeof en[key]);
    expect(String(typeof zh[key] === 'function' ? 'fn' : zh[key]).trim().length, `${key} zh 不能为空`).toBeGreaterThan(0);
    expect(String(typeof en[key] === 'function' ? 'fn' : en[key]).trim().length, `${key} en 不能为空`).toBeGreaterThan(0);
  }
}

describe('suites slice i18n (zh/en 成对)', () => {
  it('slice-local copy keys are paired, non-empty and localized', () => {
    const zh = SUITES_SLICE_COPY.zh as unknown as AnyCopy;
    const en = SUITES_SLICE_COPY.en as unknown as AnyCopy;
    assertPaired(zh, en, Object.keys(zh));
    expect(Object.keys(zh).sort()).toEqual(Object.keys(en).sort());
    const zhBadge = zh.orderBadge as (n: number) => string;
    const enBadge = en.orderBadge as (n: number) => string;
    expect(zhBadge(2)).toBe('执行顺序 2');
    expect(enBadge(2)).toBe('Execution order 2');
  });

  it('shared copy keeps the suite list / editor / unified picker keys paired', () => {
    const zh = getCopy('zh') as unknown as AnyCopy;
    const en = getCopy('en') as unknown as AnyCopy;
    assertPaired(zh, en, [
      // 列表
      'tabSuites', 'newSuite', 'searchSuites', 'clearFilters', 'emptyFiltered',
      'emptySuites', 'emptySuitesDesc', 'colCode', 'colName', 'colCaseCount',
      'colStopOnFail', 'colUpdated', 'colActions', 'moreActions', 'totalRows',
      // 行操作
      'run', 'script', 'edit', 'delete',
      // 编辑弹窗
      'suiteCreateTitle', 'suiteEditTitle', 'fieldName', 'fieldDescription',
      'suiteStopOnFailLabel',
      // 统一列表
      'suiteCasesHeading', 'suiteSearchCases', 'suitePickLabel', 'suitePickEmpty',
      'stepMoveUp', 'stepMoveDown',
      // 失败策略与删除确认 / 保存提示
      'stopOnFailYes', 'stopOnFailNo', 'confirmDeleteTitle', 'confirmDeleteSuite',
      'saved', 'deleted', 'cancel',
    ]);
    expect(zh.suiteCasesHeading).toBe('套件用例（勾选加入，按顺序执行）');
    expect(en.suiteCasesHeading).toBe('Suite Cases (check to add, run in order)');
  });
});