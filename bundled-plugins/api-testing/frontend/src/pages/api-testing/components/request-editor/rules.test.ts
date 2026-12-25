// SQL 钩子超时的提交口径（WHTEST-1698）：非法值钳到合法区间，绝不静默换默认。
import { describe, expect, it } from 'vitest';
import {
  assertionsOfOps,
  collectHooks,
  collectPostOps,
  collectRequest,
  defaultAssertionOp,
  defaultHook,
  extractsOfOps,
  normalizeHooks,
  normalizePayload,
  normalizePostOps,
  validatePostOps,
} from './rules';

describe('sql hook timeout submission', () => {
  it('clamps out-of-range timeouts instead of silently swapping in the default', () => {
    const rows = [
      { ...defaultHook('sql'), sql: 'SELECT 1', timeoutMs: 500 },
      { ...defaultHook('sql'), sql: 'SELECT 2', timeoutMs: 999999 },
      { ...defaultHook('sql'), sql: 'SELECT 3', timeoutMs: 3000 },
    ];
    const collected = collectHooks(rows as never);
    expect(collected.map((hook) => hook.timeoutMs)).toEqual([1000, 60000, 3000]);
  });

  it('keeps the default only when the timeout is empty or not a number', () => {
    const rows = [
      { ...defaultHook('sql'), sql: 'SELECT 1', timeoutMs: undefined },
      { ...defaultHook('sql'), sql: 'SELECT 2', timeoutMs: Number.NaN },
    ];
    const collected = collectHooks(rows as never);
    expect(collected.map((hook) => hook.timeoutMs)).toEqual([10000, 10000]);
    // 读回旧草稿时同样钳制，显示值与执行值一致。
    const normalized = normalizeHooks([
      { type: 'sql', sql: 'SELECT 1', timeoutMs: 300 },
      { type: 'sql', sql: 'SELECT 2' },
    ]);
    expect(normalized.map((hook) => hook.timeoutMs)).toEqual([1000, 10000]);
  });

  it('drops sql rows without a statement and blank column variables', () => {
    const rows = [
      { ...defaultHook('sql'), sql: '  ' },
      { ...defaultHook('sql'), sql: 'SELECT 1', columnVariables: [{ column: '  ', name: 'x' }, { column: 'a', name: '  ' }, { column: 'a', name: 'x' }] },
    ];
    const collected = collectHooks(rows as never);
    expect(collected).toHaveLength(1);
    expect(collected[0].columnVariables).toEqual([{ column: 'a', name: 'x' }]);
  });
});

// none / json 来回切换（WHTEST-2120）：bodyType 只决定发送时不带请求体，草稿与保存不丢弃请求体。
describe('body type switching keeps the body', () => {
  const body = '{"groupName": "1218测试"}';

  it('keeps body and contentType in the submission shape while bodyType is none', () => {
    const saved = normalizePayload({
      method: 'POST',
      path: '/system/userGroup/list',
      contentType: 'application/json',
      bodyType: 'json',
      body,
    });
    const collected = collectRequest({ ...saved, bodyType: 'none' });
    expect(collected.bodyType).toBe('none');
    expect(collected.body).toBe(body);
    expect(collected.contentType).toBe('application/json');
  });

  it('restores the body and contentType after reading back a none draft', () => {
    const stored = collectRequest(
      normalizePayload({
        method: 'POST',
        path: '/system/userGroup/list',
        contentType: 'application/json',
        bodyType: 'json',
        body,
      }),
    );
    const noneDraft = normalizePayload({ ...stored, bodyType: 'none' });
    expect(noneDraft.body).toBe(body);
    expect(noneDraft.contentType).toBe('application/json');
    const restored = normalizePayload({ ...noneDraft, bodyType: 'json' });
    expect(restored.body).toBe(body);
    expect(restored.contentType).toBe('application/json');
  });
});

// 统一后置操作（断言 / 提取与钩子同列）：归一、提交形态与校验口径。
describe('unified post ops', () => {
  it('normalizes typed ops and falls hooks back to setVar like before', () => {
    const rows = normalizePostOps([
      { type: 'assert', id: 'a1', source: 'status', property: '', operator: 'eq', value: '200' },
      { type: 'extract', variable: 'token', source: 'json', property: '$.token' },
      { type: 'script', code: 'pm.variables.set("x", "1")' },
      { type: 'nonsense' },
    ]);
    expect(rows.map((row) => row.type)).toEqual(['assert', 'extract', 'script', 'setVar']);
    expect(rows[0]).toMatchObject({ id: 'a1', source: 'status', operator: 'eq', value: '200' });
    expect(rows[1]).toMatchObject({ variable: 'token', property: '$.token' });
    expect(rows[1].id).toBeTruthy();
  });

  it('collects: blank extracts drop, hooks follow their own rules, order kept', () => {
    const rows = normalizePostOps([
      { type: 'extract', variable: '  ', source: 'json', property: '' },
      { type: 'assert', source: 'status', operator: 'eq', value: '200' },
      { type: 'sql', sql: '  ' },
      { type: 'extract', variable: 'sid', source: 'json', property: ' $.session.id ' },
    ]);
    const collected = collectPostOps(rows);
    expect(collected).toHaveLength(2);
    expect(collected[0]).toMatchObject({ type: 'assert', value: '200' });
    expect(collected[1]).toMatchObject({ type: 'extract', variable: 'sid', property: '$.session.id' });
  });

  it('keeps disabled rows as-is (content intact, no validation)', () => {
    const rows = normalizePostOps([
      { type: 'assert', source: 'status', operator: 'eq', value: '500', enabled: false },
      { type: 'extract', variable: 'h', source: 'header', property: '', enabled: false },
      { type: 'assert', source: 'status', operator: 'eq', value: '200' },
    ]);
    const collected = collectPostOps(rows);
    expect(collected).toHaveLength(3);
    expect(collected[0]).toMatchObject({ type: 'assert', value: '500', enabled: false });
    expect(collected[1]).toMatchObject({ type: 'extract', variable: 'h', enabled: false });
    expect(collected[2]).toMatchObject({ type: 'assert', value: '200', enabled: true });
  });

  it('defaultAssertionOp prefills one enabled status=200 assertion (WHTEST-2124)', () => {
    const op = defaultAssertionOp();
    expect(op).toMatchObject({ type: 'assert', source: 'status', operator: 'eq', value: '200', enabled: true });
    expect(op.id).toBeTruthy();
    // 预填行走统一后置口径：normalize 幂等、collect 提交后原样保留。
    const collected = collectPostOps(normalizePostOps([op]));
    expect(collected).toHaveLength(1);
    expect(collected[0]).toMatchObject({ type: 'assert', source: 'status', operator: 'eq', value: '200' });
  });

  it('mirror helpers keep the enabled flag (round-trip stays disabled)', () => {
    const rows = normalizePostOps([
      { type: 'assert', source: 'status', operator: 'eq', value: '500', enabled: false },
      { type: 'extract', variable: 'sid', source: 'json', property: '$.id', enabled: false },
    ]);
    expect(assertionsOfOps(rows)[0].enabled).toBe(false);
    expect(extractsOfOps(rows)[0].enabled).toBe(false);
  });

  it('keeps legacy setVar rows on round-trip (retired from the editor, still compatible)', () => {
    const rows = normalizePostOps([
      { type: 'setVar', id: 'legacy', name: 'user', value: '{{base}}-1' },
      { type: 'extract', variable: 'sid', source: 'json', property: '$.id' },
    ]);
    expect(rows[0]).toMatchObject({ id: 'legacy', type: 'setVar', name: 'user', value: '{{base}}-1' });
    const collected = collectPostOps(rows);
    expect(collected[0]).toMatchObject({ type: 'setVar', name: 'user', value: '{{base}}-1' });
    expect(collected[1]).toMatchObject({ type: 'extract', variable: 'sid' });
    const pre = normalizeHooks([{ type: 'setVar', name: 'u', value: '{{base}}' }]);
    expect(collectHooks(pre)).toMatchObject([{ type: 'setVar', name: 'u', value: '{{base}}' }]);
  });

  it('validates property / variable names and reports the index', () => {
    const rows = normalizePostOps([
      { type: 'assert', source: 'status', operator: 'eq', value: '200' },
      { type: 'assert', source: 'json', property: '  ', operator: 'eq', value: '1' },
    ]);
    expect(validatePostOps(rows)).toEqual({ issue: 'assertProperty', index: 1 });
    const badVariable = normalizePostOps([{ type: 'extract', variable: '9bad', source: 'json', property: '$' }]);
    expect(validatePostOps(badVariable)).toEqual({ issue: 'extractVariable', index: 0 });
    const ok = normalizePostOps([
      { type: 'assert', source: 'status', operator: 'eq', value: '200' },
      { type: 'extract', variable: 'sid', source: 'json', property: '$.a' },
    ]);
    expect(validatePostOps(ok)).toBeNull();
  });
});
