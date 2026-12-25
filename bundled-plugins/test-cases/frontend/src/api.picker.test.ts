import { beforeEach, describe, expect, it, vi } from 'vitest';
import { createPickerSession, fetchRequirementsByIds, pickerLoadTree, pickerVersionLabel, updateScope } from './api';
import { getCopy } from './i18n';
import type { RequirementCandidate } from './types';

const t = getCopy('zh');
const LABELS = { noDocument: t.noDocument, noModule: t.noModule };

const REQ_LIST_EXPORT = 'requirements.list@1';

interface BridgeSpy {
  pluginCall: ReturnType<typeof vi.fn>;
  invoke: ReturnType<typeof vi.fn>;
  listAvailable: ReturnType<typeof vi.fn>;
}

function makeRequirement(index: number): Record<string, unknown> {
  const no = String(index).padStart(3, '0');
  return {
    id: `r${no}`,
    code: `REQ-${no}`,
    title: `需求 ${no}`,
    priority: 'P1',
    moduleName: '认证模块',
    moduleId: 'm1',
    documentId: 'd1',
    documentName: '用户文档',
    docVersionId: 'dv1',
    description: `desc ${no}`,
    changeTag: index === 4 ? 'deleted' : index === 2 ? 'modified' : '',
  };
}

function installBridge(overrides: Partial<BridgeSpy> = {}): BridgeSpy {
  const spy: BridgeSpy = {
    pluginCall: vi.fn(async () => ({ items: [], total: 0 })),
    invoke: vi.fn(async () => ({})),
    listAvailable: vi.fn(async () => undefined),
    ...overrides,
  };
  (window as unknown as { PLUGIN_BRIDGE: unknown }).PLUGIN_BRIDGE = {
    startHandshake() {},
    rpc() {},
    invoke: spy.invoke,
    aiComplete() {},
    cancelAiCalls() {},
    download() {},
    listAvailable() {},
    pluginCall: spy.pluginCall,
    reportHeight() {},
    onTheme() { return () => {}; },
    onContextChanged() { return () => {}; },
    onSlot() { return () => {}; },
    getContext() { return null; },
    utf8ToBase64() { return ''; },
  };
  return spy;
}

/** Loose-typed pluginCall responder so vi.fn keeps vitest's default mock typing. */
function pluginCallResponder(
  fn: (pluginId: string, exportName: string, params: Record<string, unknown>) => Promise<unknown>,
) {
  return vi.fn(async (...args: unknown[]) =>
    fn(args[0] as string, args[1] as string, (args[2] || {}) as Record<string, unknown>));
}

function reqListResponses(pages: Record<string, unknown>[][], total: number) {
  return async (_pluginId: string, _exportName: string, params: Record<string, unknown>) => {
    if (params.archived !== false) throw new Error('unexpected params');
    const page = Number(params.page || 1);
    const items = pages[page - 1] || [];
    return { items, total };
  };
}

beforeEach(() => {
  updateScope({ versionId: 'v1', scope: 'all', versionNames: { v1: 'V1.0', v2: 'V2.0' } });
  delete (window as unknown as { PLUGIN_BRIDGE?: unknown }).PLUGIN_BRIDGE;
});

describe('pickerVersionLabel (版本范围挑选口径)', () => {
  it('labels rows in the all-versions scope: row name first, host mapping, raw id, fallback', () => {
    expect(pickerVersionLabel({ projectVersionName: 'V9.9' }, '未分配版本')).toBe('V9.9');
    expect(pickerVersionLabel({ projectVersionId: 'v2' }, '未分配版本')).toBe('V2.0');
    expect(pickerVersionLabel({ projectVersionId: 'v-x' }, '未分配版本')).toBe('v-x');
    expect(pickerVersionLabel({}, '未分配版本')).toBe('未分配版本');
  });

  it('shows no label in the current-version scope', () => {
    updateScope({ versionId: 'v1', scope: 'current' });
    expect(pickerVersionLabel({ projectVersionId: 'v1', projectVersionName: 'V1.0' }, '未分配版本')).toBe('');
  });
});

describe('pickerLoadTree', () => {
  it('builds the document → module → requirement tree with linked-case counts merged', async () => {
    const spy = installBridge({
      pluginCall: vi.fn(async () => ({
        items: [makeRequirement(1), makeRequirement(2), makeRequirement(4)],
        total: 3,
      })),
      invoke: vi.fn(async (_action: string, _method: string, payload: Record<string, unknown>) => {
        expect(payload.withTree).toBe(true);
        // 全部版本范围（版本范围挑选口径）：不钉生效版本，计数跟随宿主范围（全量）。
        expect(payload.projectVersionId).toBeUndefined();
        return {
          items: [{ id: 'r001' }],
          tree: {
            requirements: [
              { id: 'r001', count: 3 },
              { id: 'r002', count: 1 },
            ],
          },
        };
      }),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '', LABELS);

    expect(session.error).toBeNull();
    expect(session.total).toBe(3);
    expect(session.fetched).toBe(3);
    expect(session.capped).toBe(false);
    expect(session.tree.length).toBe(1);
    const [doc] = session.tree;
    expect(doc.documentName).toBe('用户文档');
    const reqs = doc.modules[0].requirements;
    // The deleted r004 never reaches the tree (deleted points are filtered), but stays in
    // `items` so a stale pick made before the deletion can still be detected and dropped.
    expect(reqs.map((req) => req.requirementId)).toEqual(['r001', 'r002']);
    expect(reqs[0].caseCount).toBe(3);
    expect(reqs[1].caseCount).toBe(1);
    // The revision tag rides through for the picker's 新增 / 变更 row tags.
    expect(reqs[1].changeTag).toBe('modified');
    expect([...session.items.keys()]).toEqual(['r001', 'r002', 'r004']);
    // Requirements list follows the host scope too: 全部版本不带 projectVersionId 过滤。
    const listParams = spy.pluginCall.mock.calls[0][2] as Record<string, unknown>;
    expect(listParams.projectVersionId).toBeUndefined();
    expect(listParams.pageSize).toBe(50);
  });

  it('pins an explicit version for the picker (editing an older case)', async () => {
    const spy = installBridge({
      listAvailable: vi.fn(async () => [
        { export: REQ_LIST_EXPORT, available: true },
        { export: 'documents.list@1', available: true },
      ]),
      pluginCall: pluginCallResponder(async (_pluginId: string, exportName: string, params: Record<string, unknown>) => {
        if (exportName === REQ_LIST_EXPORT) {
          return { items: [makeRequirement(1)], total: 1 };
        }
        if (exportName === 'documents.list@1') {
          expect(params.projectVersionId).toBe('v9');
          return { items: [], total: 0 };
        }
        throw new Error(`unexpected export ${exportName}`);
      }),
      invoke: vi.fn(async (_action: string, _method: string, payload: Record<string, unknown>) => {
        // 关联用例计数同样钉在显式版本上。
        expect(payload.projectVersionId).toBe('v9');
        return { items: [], tree: { requirements: [] } };
      }),
    });

    const session = createPickerSession({ versionId: 'v9' });
    await pickerLoadTree(session, '', LABELS);

    expect(session.error).toBeNull();
    const listParams = spy.pluginCall.mock.calls[0][2] as Record<string, unknown>;
    expect(listParams.projectVersionId).toBe('v9');
  });

  it('auto-fetches every page up to the 300-item cap and reports the cap', async () => {
    // 320 requirements, 50 per page: 7 pages requested, stopped at 300.
    const all = Array.from({ length: 320 }, (_, i) => makeRequirement(i + 1));
    const pages: Record<string, unknown>[][] = [];
    for (let start = 0; start < all.length; start += 50) pages.push(all.slice(start, start + 50));
    installBridge({
      pluginCall: pluginCallResponder(reqListResponses(pages, 320)),
      invoke: vi.fn(async () => ({})),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '', LABELS);

    expect(session.fetched).toBe(300);
    expect(session.capped).toBe(true);
    expect(session.total).toBe(320);
    expect(session.tree.length).toBe(1);
    expect(session.items.size).toBe(300);
  });

  it('walks the page-size ladder down on response_too_large and keeps paging from there', async () => {
    const all = Array.from({ length: 60 }, (_, i) => makeRequirement(i + 1));
    const pages: Record<string, unknown>[][] = [
      all.slice(0, 25),
      all.slice(25, 50),
      all.slice(50, 60),
    ];
    const sizesSeen: number[] = [];
    installBridge({
      pluginCall: pluginCallResponder(async (_p: string, _e: string, params: Record<string, unknown>) => {
        sizesSeen.push(Number(params.pageSize));
        if (Number(params.pageSize) === 50) {
          throw new Error('response_too_large');
        }
        const page = Number(params.page || 1);
        return { items: pages[page - 1] || [], total: 60 };
      }),
      invoke: vi.fn(async () => ({})),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '', LABELS);

    expect(sizesSeen).toEqual([50, 25, 25, 25]);
    expect(session.fetched).toBe(60);
    expect(session.capped).toBe(false);
    expect(session.sizeIdx).toBe(1);
  });

  it('passes the keyword to the requirements list and refetches from scratch', async () => {
    const spy = installBridge({
      pluginCall: pluginCallResponder(reqListResponses([[makeRequirement(1), makeRequirement(2)]], 2)),
      invoke: vi.fn(async () => ({})),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '  密码  ', LABELS);

    const firstParams = spy.pluginCall.mock.calls[0][2] as Record<string, unknown>;
    expect(firstParams.keyword).toBe('密码');
    expect(session.fetched).toBe(2);

    await pickerLoadTree(session, '', LABELS);
    const secondParams = spy.pluginCall.mock.calls[1][2] as Record<string, unknown>;
    expect(secondParams.keyword).toBeUndefined();
    expect(session.fetched).toBe(2);
    expect(session.error).toBeNull();
  });

  it('surfaces a requirements-list failure as the session error and keeps prior tree empty', async () => {
    installBridge({
      pluginCall: vi.fn(async () => { throw new Error('boom'); }),
      invoke: vi.fn(async () => ({})),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '', LABELS);

    expect(session.loading).toBe(false);
    expect(session.error).toBe('boom');
    expect(session.tree).toEqual([]);
  });

  it('drops catalog-seeded points the version-filtered list did not return (they could never check)', async () => {
    // documents.list@1 seeds every live point of version-matched documents; requirements.list@1
    // returns only rows of the pinned version. r009 / r010 are catalog points of other versions
    // (cross-version baselines, unbound rows): seeding them would render rows that `applyPick`
    // silently drops — rendered but uncheckable.
    const spy = installBridge({
      listAvailable: vi.fn(async () => [
        { export: REQ_LIST_EXPORT, available: true },
        { export: 'documents.list@1', available: true },
      ]),
      pluginCall: pluginCallResponder(async (_pluginId: string, exportName: string, params: Record<string, unknown>) => {
        if (exportName === REQ_LIST_EXPORT) {
          return { items: [makeRequirement(1), makeRequirement(2)], total: 2 };
        }
        if (exportName === 'documents.list@1') {
          // Guard the delivery path: the catalog rides the host scope with the requirement
          // points attached (withRequirements) — 全部版本不带版本过滤（版本范围挑选口径）。
          expect(params.withRequirements).toBe(true);
          expect(params.projectVersionId).toBeUndefined();
          return {
            items: [
              {
                id: 'd1', name: '用户文档',
                modules: [{
                  id: 'm1', name: '认证模块',
                  requirements: [
                    { id: 'r001', code: 'REQ-001', title: '需求 001', changeTag: '' },
                    { id: 'r002', code: 'REQ-002', title: '需求 002', changeTag: 'modified' },
                    { id: 'r009', code: 'REQ-009', title: '别的版本的需求', changeTag: '' },
                  ],
                }],
              },
              {
                id: 'd2', name: '纯别版文档',
                modules: [{ id: 'm2', name: '别版模块', requirements: [{ id: 'r010', code: 'REQ-010', title: '别版 010', changeTag: '' }] }],
              },
            ],
            total: 2,
          };
        }
        throw new Error(`unexpected export ${exportName}`);
      }),
      invoke: vi.fn(async () => ({})),
    });

    const session = createPickerSession();
    await pickerLoadTree(session, '', LABELS);

    expect(session.error).toBeNull();
    // d1 keeps the two list-backed points (seeds merge with their list rows); d2 loses its only
    // point and disappears from the picker entirely.
    expect(session.tree.map((doc) => doc.documentName)).toEqual(['用户文档']);
    const reqs = session.tree[0].modules[0].requirements;
    expect(reqs.map((req) => req.requirementId)).toEqual(['r001', 'r002']);
    expect(reqs[1].changeTag).toBe('modified');
    // The dropped points never enter the candidate map either.
    expect([...session.items.keys()].sort()).toEqual(['r001', 'r002']);
    expect(spy.pluginCall).toHaveBeenCalled();
  });
});

describe('fetchRequirementsByIds (一键同步按批取需求)', () => {
  const pad = (no: number) => `r${String(no).padStart(3, '0')}`;
  const knownIds = (count: number) => Array.from({ length: count }, (_, i) => pad(i + 1));

  /** Answers `requirements.list@1` with the rows it has; `before` may throw for a given batch. */
  function syncBridge(known: Set<string>, before?: (ids: string[]) => void) {
    return installBridge({
      pluginCall: pluginCallResponder(async (_pluginId: string, exportName: string, params: Record<string, unknown>) => {
        if (exportName !== REQ_LIST_EXPORT) throw new Error(`unexpected export ${exportName}`);
        const ids = (params.ids as string[]) || [];
        before?.(ids);
        return {
          items: ids.filter((id) => known.has(id)).map((id) => makeRequirement(Number(id.slice(1)))),
          total: known.size,
        };
      }),
      invoke: vi.fn(async () => ({})),
    });
  }

  it('reads 50 ids per list call, one call at a time, and answers in the order asked for', async () => {
    // 119 live points plus a vanished one, a duplicate and a blank in the scope: 120 distinct ids asked.
    const known = new Set(knownIds(120).filter((id) => id !== 'r010'));
    const spy = syncBridge(known);

    const out = await fetchRequirementsByIds([...known, 'r010', 'r001', 'r010', ' ']);

    const calls = spy.pluginCall.mock.calls.map((call) => call[2] as { ids: string[]; page: number; pageSize: number });
    expect(calls.map((call) => call.ids.length)).toEqual([50, 50, 20]);
    expect(calls.every((call) => call.page === 1 && call.pageSize === call.ids.length)).toBe(true);
    expect(out.map((item) => item.id)).toEqual([...known]);
    expect(out[0]).toMatchObject({ id: 'r001', title: '需求 001', description: 'desc 001', moduleName: '认证模块' });
  });

  it('halves a batch that outruns the gateway response cap until it fits', async () => {
    const known = new Set(knownIds(60));
    const sizes: number[] = [];
    syncBridge(known, (ids) => {
      sizes.push(ids.length);
      if (ids.length > 30) {
        throw Object.assign(new Error('too large'), { code: 'plugin_interop_payload_too_large' });
      }
    });

    const out = await fetchRequirementsByIds([...known]);

    expect(sizes).toEqual([50, 25, 25, 10]);
    expect(out).toHaveLength(60);
  });

  it('surfaces a provider failure instead of silently syncing fewer requirements', async () => {
    installBridge({
      pluginCall: vi.fn(async () => ({ ok: false, code: 'project_required', message: '缺少项目' })),
      invoke: vi.fn(async () => ({})),
    });

    await expect(fetchRequirementsByIds(['r001'])).rejects.toMatchObject({
      code: 'project_required',
      message: '缺少项目',
    });
  });

  it('asks nothing for an empty scope', async () => {
    const spy = installBridge();

    expect(await fetchRequirementsByIds(['', '  '])).toEqual([]);
    expect(spy.pluginCall).not.toHaveBeenCalled();
  });
});
