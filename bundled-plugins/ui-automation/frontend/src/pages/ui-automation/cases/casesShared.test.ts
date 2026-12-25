import { describe, expect, it } from 'vitest';
import type { InteropItem } from '../../../types';
import { batchBySourceVersion, loadInteropItems } from './shared';

describe('batchBySourceVersion（跨版本勾选按版本分组（版本范围挑选口径））', () => {
  const items = [
    { id: 'a', versionId: 'pv-old' },
    { id: 'b', versionId: '' },
    { id: 'c', versionId: 'pv-old' },
    { id: 'd', versionId: 'pv-new' },
  ];

  it('按源用例自身版本分组、组内再按并发切片；无版本的条目回退生效版本', () => {
    const batches = batchBySourceVersion(['a', 'b', 'c', 'd'], items, 2, 'pv-cur');
    // 组序按版本首见：pv-old（a/c）→ 回退组 pv-cur（b）→ pv-new（d）。
    expect(batches).toEqual([
      { versionId: 'pv-old', caseIds: ['a', 'c'] },
      { versionId: 'pv-cur', caseIds: ['b'] },
      { versionId: 'pv-new', caseIds: ['d'] },
    ]);
  });

  it('组内切片沿用并发切分口径；单一版本时与纯并发切分逐条一致', () => {
    const many = Array.from({ length: 5 }, (_, i) => ({ id: 'x' + i, versionId: 'pv-one' }));
    const ids = many.map((item) => item.id);
    expect(batchBySourceVersion(ids, many, 2, 'pv-cur')).toEqual([
      { versionId: 'pv-one', caseIds: ['x0', 'x1'] },
      { versionId: 'pv-one', caseIds: ['x2', 'x3'] },
      { versionId: 'pv-one', caseIds: ['x4'] },
    ]);
    // 清单里没有的 id（理论上不出现）同样回退生效版本；空选择零批次。
    expect(batchBySourceVersion(['zz'], [], 8, 'pv-cur')).toEqual([
      { versionId: 'pv-cur', caseIds: ['zz'] },
    ]);
    expect(batchBySourceVersion([], items, 8, 'pv-cur')).toEqual([]);
  });
});

/** 伪造提供方分页：`requirementUnlinked` 为真时返回未关联需求子集，否则返回全量（WHTEST-2398 口径）。 */
function pagedProvider(all: InteropItem[], unlinked: InteropItem[]) {
  const calls: Array<Record<string, unknown>> = [];
  const page = (rows: InteropItem[], params: Record<string, unknown>) => {
    const size = Number(params.pageSize ?? 50);
    const start = (Number(params.page ?? 1) - 1) * size;
    return { items: rows.slice(start, start + size), total: rows.length };
  };
  return {
    calls,
    call: async (_pluginId: string, _exportName: string, params?: Record<string, unknown>) => {
      const p = params ?? {};
      calls.push(p);
      return page(p.requirementUnlinked === true ? unlinked : all, p);
    },
  };
}

describe('loadInteropItems（一次拉全：WHTEST-2398 专项通道先于主通道）', () => {
  const linked = (i: number): InteropItem =>
    ({ id: 'l' + i, code: 'TC-' + String(i).padStart(3, '0'), name: '关联' + i, documentId: 'doc-1' }) as InteropItem;
  const unlinked = (i: number): InteropItem =>
    ({ id: 'u' + i, code: 'TC-' + String(300 + i).padStart(3, '0'), name: '独立' + i }) as InteropItem;

  it('专项通道先于主通道执行，请求带 requirementUnlinked: true；未关联条目先入清单、不写 total', async () => {
    // 主通道按编号升序翻页：未关联用例沉在窗口之外；专项请求先把它拉齐（不再有 300 条上限）。
    const provider = pagedProvider(
      Array.from({ length: 300 }, (_, i) => linked(i + 1)),
      [unlinked(1), unlinked(2)],
    );
    const res = await loadInteropItems({ source: 'cases', call: provider.call });
    expect(res.error).toBeNull();
    expect(res.items.filter((it) => String(it.id).startsWith('u'))).toHaveLength(2);
    // 首个请求是专项通道（requirementUnlinked: true、page 1、200 条/页）；短页触底只此一次。
    expect(provider.calls[0]).toMatchObject({ page: 1, pageSize: 200, requirementUnlinked: true });
    expect(provider.calls.filter((p) => p.requirementUnlinked === true)).toHaveLength(1);
    // 主通道 300 条按 200 条/页自动翻两页（200 + 短页 100）拉全。
    expect(provider.calls[1]).toMatchObject({ page: 1, pageSize: 200 });
    expect(provider.calls.filter((p) => p.requirementUnlinked !== true).map((p) => p.page)).toEqual([1, 2]);
    // total 仍是主通道的全量口径（300），不被专项通道的 2 覆盖；清单 = 300 关联 + 2 未关联。
    expect(res.total).toBe(300);
    expect(res.items).toHaveLength(302);
  });

  it('一次拉全：自动翻页到穷尽（200 条/页），onProgress 每页带回累计快照与总量', async () => {
    const provider = pagedProvider(
      Array.from({ length: 450 }, (_, i) => linked(i + 1)),
      [],
    );
    const progress: Array<{ count: number; total: number }> = [];
    const res = await loadInteropItems({
      source: 'cases',
      call: provider.call,
      onProgress: (items, total) => progress.push({ count: items.length, total }),
    });
    expect(res.items).toHaveLength(450);
    expect(res.total).toBe(450);
    // 空专项通道 1 次 + 主通道 3 页（200+200+短页 50）。
    expect(provider.calls).toHaveLength(4);
    expect(provider.calls.filter((p) => p.requirementUnlinked !== true).map((p) => p.page)).toEqual([1, 2, 3]);
    // 每页落定即推进：0 → 200 → 400 → 450；专项通道不写 total（回落已加载数），主通道落定后为全量。
    expect(progress.map((p) => p.count)).toEqual([0, 200, 400, 450]);
    expect(progress.map((p) => p.total)).toEqual([0, 450, 450, 450]);
  });

  it('整页零新增即终止：提供方原地打转（无视页码、总量虚高）不空转', async () => {
    const stuck = Array.from({ length: 200 }, (_, i) => linked(i + 1));
    const calls: Array<Record<string, unknown>> = [];
    const call = async (_p: string, _e: string, params?: Record<string, unknown>) => {
      calls.push(params ?? {});
      return { items: stuck, total: 10000 };
    };
    const res = await loadInteropItems({ source: 'cases', call });
    // 专项通道第二页零新增即停，主通道首页同样零新增即停——共 3 次请求、200 条。
    expect(calls).toHaveLength(3);
    expect(res.items).toHaveLength(200);
    expect(res.total).toBe(10000);
  });

  it('旧提供方忽略 requirementUnlinked 时整份返回，按 id 去重不产生重复', async () => {
    const rows = [linked(1), unlinked(1)];
    const calls: Array<Record<string, unknown>> = [];
    const call = async (_p: string, _e: string, params?: Record<string, unknown>) => {
      calls.push(params ?? {});
      const p = params ?? {};
      const size = Number(p.pageSize ?? 50);
      const start = (Number(p.page ?? 1) - 1) * size;
      return { items: rows.slice(start, start + size), total: rows.length };
    };
    const res = await loadInteropItems({ source: 'cases', call });
    expect(res.items.map((it) => it.id)).toEqual(['l1', 'u1']);
    expect(res.items.filter((it) => it.id === 'l1')).toHaveLength(1);
  });

  it('专项通道触底降档仍失败：错误带出、主通道照常加载（200→50→25→10 四档）', async () => {
    let unlinkedCalls = 0;
    const call = async (_p: string, _e: string, params?: Record<string, unknown>) => {
      if (params?.requirementUnlinked === true) {
        unlinkedCalls += 1;
        throw new Error('boom');
      }
      return { items: [linked(1)], total: 1 };
    };
    const res = await loadInteropItems({ source: 'cases', call });
    // 200 → 50 → 25 → 10 四档都试过才收口，且只收口专项通道。
    expect(unlinkedCalls).toBe(4);
    expect(res.error).toBeInstanceOf(Error);
    expect(res.items.map((it) => it.id)).toEqual(['l1']);
  });
});
