import { describe, expect, it } from 'vitest';
import { normalizeUiLinkedCasesResponse, visibleModulesOf } from './shared';
import type { RequirementDocument } from '../../../../types';

/** t-1120：模块树版本联动口径——与服务端 list_documents 同一规则（纯函数直测）。 */

function doc(mods: unknown[], versions: { id: string }[]): RequirementDocument {
  return { id: 'doc-1', name: 'D', docType: 'PRD', modules: mods as RequirementDocument['modules'], versionsSummary: versions } as RequirementDocument;
}

const MOD = (over: Record<string, unknown>) => ({ id: 'm', name: '甲', ...over });

describe('visibleModulesOf', () => {
  const versions = [{ id: 'v2' }, { id: 'v1' }];

  it('不带 docVersionId 返回并集（含已删除）', () => {
    const d = doc([MOD({ docVersionId: 'v1' }), MOD({ id: 'm2', deleted: true, deletedAtDocVersionId: 'v2' })], versions);
    expect(visibleModulesOf(d, '').map((m) => m.id)).toEqual(['m', 'm2']);
  });

  it('选中修订版显示当时可见集合（v1：乙未删除、甲已存在）', () => {
    const d = doc([MOD({ docVersionId: 'v2', firstDocVersionId: 'v1' }), MOD({ id: 'm2', deleted: true, deletedAtDocVersionId: 'v2', docVersionId: 'v1', firstDocVersionId: 'v1' }), MOD({ id: 'm3', docVersionId: 'v2', firstDocVersionId: 'v2' })], versions);
    expect(visibleModulesOf(d, 'v1').map((m) => m.id)).toEqual(['m', 'm2']);
  });

  it('选中修订版 v2：v1 删除的模块不再显示，v2 新增模块出现', () => {
    const d = doc([MOD({ docVersionId: 'v2', firstDocVersionId: 'v1' }), MOD({ id: 'm2', deleted: true, deletedAtDocVersionId: 'v2', docVersionId: 'v1', firstDocVersionId: 'v1' }), MOD({ id: 'm3', docVersionId: 'v2', firstDocVersionId: 'v2' })], versions);
    expect(visibleModulesOf(d, 'v2').map((m) => m.id)).toEqual(['m', 'm3']);
  });

  it('未知修订版返回空集合；缺失版本标记的旧数据视为最早存在（一直可见）', () => {
    const d = doc([MOD({})], versions);
    expect(visibleModulesOf(d, 'nope')).toEqual([]);
    expect(visibleModulesOf(d, 'v2').map((m) => m.id)).toEqual(['m']);
  });

  it('升版勾选集未勾选的存量模块打删标后：选新修订版不含它，旧修订版与并集仍可见', () => {
    // J1dwnddMUNbk4UhX 用户裁决 2026-12-19：勾选集升版后未勾选模块软删打标；
    // 前端口径必须与之一致（V3 不再显示已移除模块，V1/V2/全部文档版本仍可见）。
    const three = [{ id: 'v3' }, { id: 'v2' }, { id: 'v1' }];
    const d = doc([
      MOD({ id: 'm-login', name: '用户登录', docVersionId: 'v3', firstDocVersionId: 'v1' }),
      MOD({ id: 'm-reset', name: '重置密码', docVersionId: 'v2', firstDocVersionId: 'v1', deleted: true, deletedAtDocVersionId: 'v3' }),
    ], three);
    expect(visibleModulesOf(d, 'v3').map((m) => m.id)).toEqual(['m-login']);
    expect(visibleModulesOf(d, 'v2').map((m) => m.id)).toEqual(['m-login', 'm-reset']);
    expect(visibleModulesOf(d, 'v1').map((m) => m.id)).toEqual(['m-login', 'm-reset']);
    expect(visibleModulesOf(d, '').map((m) => m.id)).toEqual(['m-login', 'm-reset']);
  });
});

/** t-1295：关联用例第二组（UI 自动化用例）——cases.list@1 扁平分页按需求快照拆组。 */
const UI_CASE = (over: Record<string, unknown>) => ({
  id: 'ui-1',
  code: 'UI-001',
  name: '登录页冒泡',
  module: '登录',
  priority: 'P1',
  stepCount: 4,
  versionId: 'v1',
  updatedAt: '2026-12-18T10:00:00Z',
  latestExec: { status: 'passed', runCode: 'R1', runAt: '2026-12-18T10:00:00Z' },
  requirements: [{ id: 'req-1', code: 'REQ-1', title: '登录' }],
  ...over,
});

describe('normalizeUiLinkedCasesResponse', () => {
  it('按用例自带的需求快照拆回每组；每个传入 ID 都有一项（0 条 = 空组）', () => {
    const res = {
      items: [
        UI_CASE({}),
        UI_CASE({ id: 'ui-2', code: 'UI-002', requirements: [{ id: 'req-1' }, { id: 'req-2' }] }),
        UI_CASE({ id: 'ui-3', code: 'UI-003', requirements: [{ id: 'req-other' }] }),
        UI_CASE({ id: 'ui-4', code: 'UI-004', requirements: [] }),
      ],
    };
    const out = normalizeUiLinkedCasesResponse(res, ['req-1', 'req-2']);
    expect(out.get('req-1')?.total).toBe(2);
    expect(out.get('req-1')?.cases.map((c) => c.code)).toEqual(['UI-001', 'UI-002']);
    expect(out.get('req-2')?.total).toBe(1);
    // 每个传入 ID 都要有一项，即使没有命中
    expect(normalizeUiLinkedCasesResponse(res, ['req-1', 'req-miss']).get('req-miss')).toEqual({ total: 0, cases: [] });
  });

  it('同一条用例的需求快照重复引用同一需求只计一次；非法字段回落安全值', () => {
    const res = { items: [UI_CASE({ requirements: [{ id: 'req-1' }, { id: 'req-1' }] })] };
    const bucket = normalizeUiLinkedCasesResponse(res, ['req-1']).get('req-1');
    expect(bucket?.total).toBe(1);
    const row = bucket?.cases[0];
    expect(row?.title).toBe('登录页冒泡');
    expect(row?.execStatus).toBe('passed');
  });

  it('非对象响应、缺 latestExec 与坏 priority 的行回落：title 取 name、priority P1、无执行结局', () => {
    const out = normalizeUiLinkedCasesResponse(null, ['req-1']);
    expect(out.get('req-1')).toEqual({ total: 0, cases: [] });
    const bucket = normalizeUiLinkedCasesResponse(
      { items: [UI_CASE({ priority: 'X', stepCount: -3, latestExec: null, name: '' })] },
      ['req-1'],
    ).get('req-1');
    expect(bucket?.total).toBe(1);
    expect(bucket?.cases[0]).toMatchObject({ title: '', priority: 'P1', stepsCount: 0, execStatus: '' });
  });
});
