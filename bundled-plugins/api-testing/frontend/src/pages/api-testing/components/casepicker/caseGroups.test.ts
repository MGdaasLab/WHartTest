/**
 * Grouping pins of the shared test-case picker, migrated from the node/vm harness in
 * tests/test_api_testing_case_picker_groups.py that drove the vanilla `ui/casegroups.js`:
 * requirement ids dedupe order-stably, coordinates prefer the live requirements-plugin values
 * (page-session cache, one batch, permanent-error breaker — api.ts `resolveRequirementCoords`)
 * and fall back to the case's requirement snapshot, then to the case's own module field, and
 * finally to the "no document" / "unassigned module" buckets which always sort last. The
 * bilingual group copy (`pickGroupAll` / bucket names) is pinned here too; key parity between
 * zh and en lives in src/i18n/parity.test.ts.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { resetInteropSession, resolveRequirementCoords } from '../../../../api';
import { en } from '../../../../i18n/en';
import { zh } from '../../../../i18n/zh';
import {
  buildTree,
  groupOf,
  requirementIdsOf,
  type CoordMap,
  type DocGroup,
  type RawCase,
  type ReqCoords,
} from './caseGroups';

const COORDS: CoordMap = {
  r1: { documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-auth', moduleName: '账号' },
  r6: { documentId: 'doc-login', documentName: '登录需求（新）', moduleId: 'mod-auth', moduleName: '账号' },
  r7: { documentId: 'doc-z', documentName: '需求文档Z', moduleId: 'mod-z', moduleName: '模块Z' },
};

const ITEMS: RawCase[] = [
  { id: 'c1', code: 'TC-0001', title: '登录成功', module: '登录', priority: 'P1', status: 'approved', requirements: [{ id: 'r1' }] },
  { id: 'c2', code: 'TC-0002', title: '订单列表', module: '订单 / 列表', priority: 'P2', status: 'approved', requirements: [{ id: 'r2', documentId: 'doc-order', documentName: '订单需求', moduleId: 'mod-order', moduleName: '订单' }] },
  { id: 'c3', code: 'TC-0003', title: '手工用例', module: '安全', priority: 'P1', status: 'approved', requirements: [] },
  { id: 'c4', code: 'TC-0004', title: '无模块', module: '', priority: 'P1', status: 'approved', requirements: [] },
  { id: 'c5', code: 'TC-0005', title: '快照有文档没模块', module: '用例模块', priority: 'P1', status: 'approved', requirements: [{ id: 'r5', documentId: 'doc-x', documentName: '文档X' }] },
  { id: 'c6', code: 'TC-0006', title: '旧快照靠解析', module: '解析模块', priority: 'P1', status: 'approved', requirements: [{ id: 'r6' }] },
  { id: 'c7', code: 'TC-0007', title: '多需求选第一条带文档', module: '多需求', priority: 'P1', status: 'approved', requirements: [{ id: 'r7' }, { id: 'r2' }] },
];

function stubBridge(pluginCall: (pluginId: string, exportName: string, payload?: Record<string, unknown>) => Promise<unknown>): void {
  window.PLUGIN_BRIDGE = {
    pluginCall,
    // 共享套件先探测提供方可用性（一次 listAvailable）；两个需求侧导出默认可用。
    listAvailable: async () => [
      { pluginId: 'com.wharttest.requirements', export: 'requirements.coords@1', available: true },
      { pluginId: 'com.wharttest.requirements', export: 'documents.list@1', available: true },
    ],
  } as unknown as typeof window.PLUGIN_BRIDGE;
}

function flat(tree: DocGroup[]): { doc: string; modules: string[]; ids: string[] }[] {
  return tree.map((doc) => ({
    doc: doc.name,
    modules: doc.modules.map((mod) => mod.name),
    ids: doc.items.map((item) => String(item.id)),
  }));
}

describe('caseGroups grouping rules', () => {
  it('deduplicates the requirement ids of one case, order-stable', () => {
    expect(requirementIdsOf(ITEMS[0])).toEqual(['r1']);
    expect(requirementIdsOf(ITEMS[6])).toEqual(['r7', 'r2']);
    expect(requirementIdsOf(ITEMS[2])).toEqual([]);
    expect(requirementIdsOf({ id: 'c8', requirements: [{ id: ' r9 ' }, { id: 'r9' }, 'junk'] })).toEqual(['r9']);
  });

  it('falls back from live coordinates to snapshots to the case module, buckets last', () => {
    // Before anything is resolved (or the provider is off): the snapshots rule.
    // c1's snapshot has no coordinates: no-document bucket + the case's own module.
    expect(groupOf(ITEMS[0], {}, 'zh')).toEqual({
      docKey: '__no_doc__', docName: '未关联文档', modKey: '登录', modName: '登录',
    });
    // c2's snapshot carries coordinates: grouped by the snapshot document / module.
    expect(groupOf(ITEMS[1], {}, 'zh')).toEqual({
      docKey: 'doc-order', docName: '订单需求', modKey: 'mod-order', modName: '订单',
    });
    // No linked requirement at all: own module; empty module falls to the bucket.
    expect(groupOf(ITEMS[2], {}, 'zh')).toEqual({
      docKey: '__no_doc__', docName: '未关联文档', modKey: '安全', modName: '安全',
    });
    expect(groupOf(ITEMS[3], {}, 'zh')).toEqual({
      docKey: '__no_doc__', docName: '未关联文档', modKey: '__no_module__', modName: '未分配模块',
    });
    // Snapshot has a document but no module: the case's own module field is the fallback.
    expect(groupOf(ITEMS[4], {}, 'zh')).toEqual({
      docKey: 'doc-x', docName: '文档X', modKey: '用例模块', modName: '用例模块',
    });

    // After the coordinates resolve, the live values win: the renamed document shows under its
    // new name, the module comes from the requirement, and the first requirement with document
    // coordinates wins over later ones.
    expect(groupOf(ITEMS[0], COORDS, 'zh')).toEqual({
      docKey: 'doc-login', docName: '登录需求', modKey: 'mod-auth', modName: '账号',
    });
    expect(groupOf(ITEMS[5], COORDS, 'zh')).toEqual({
      docKey: 'doc-login', docName: '登录需求（新）', modKey: 'mod-auth', modName: '账号',
    });
    expect(groupOf(ITEMS[6], COORDS, 'zh')).toEqual({
      docKey: 'doc-z', docName: '需求文档Z', modKey: 'mod-z', modName: '模块Z',
    });
    // A requirement the requirements side no longer has (null coords) falls back to its snapshot.
    const missing: CoordMap = { r2: null };
    expect(groupOf(ITEMS[1], missing, 'zh')).toEqual({
      docKey: 'doc-order', docName: '订单需求', modKey: 'mod-order', modName: '订单',
    });
  });

  it('builds the document → module tree with the fallback buckets sorted last', () => {
    const tree = buildTree(
      [
        { id: 'a', module: 'M1', requirements: [] },
        { id: 'b', module: 'M2', requirements: [{ id: 'rb', documentId: 'db', documentName: 'Beta' }] },
        { id: 'c', module: 'M2', requirements: [{ id: 'rc', documentId: 'da', documentName: 'Alpha', moduleId: 'mz', moduleName: 'Zed' }] },
        { id: 'd', module: 'M2', requirements: [{ id: 'rd', documentId: 'da', documentName: 'Alpha', moduleId: 'ma', moduleName: 'Amber' }] },
      ],
      {},
      'en',
    );
    expect(flat(tree)).toEqual([
      { doc: 'Alpha', modules: ['Amber', 'Zed'], ids: ['c', 'd'] },
      { doc: 'Beta', modules: ['M2'], ids: ['b'] },
      { doc: 'No linked document', modules: ['M1'], ids: ['a'] },
    ]);
  });

  it('resolves id-only group names through the requirements catalog before the raw id', () => {
    // 老快照只存了 id（保存时没带上名称）且坐标解析不到（需求已删 / 提供方不可用）：
    // 组名按需求目录的当前文档 / 模块名展示，不再露出 doc-xxx 形式的内部 id。
    const names = {
      documentNames: new Map([['doc-legacy', '遗留需求文档']]),
      moduleNames: new Map([['mod-legacy', '遗留模块']]),
    };
    const legacy: RawCase = {
      id: 'c9',
      module: '',
      priority: 'P1',
      status: 'approved',
      requirements: [{ id: 'r9', documentId: 'doc-legacy', moduleId: 'mod-legacy' }],
    };
    expect(groupOf(legacy, {}, 'zh', names)).toEqual({
      docKey: 'doc-legacy', docName: '遗留需求文档', modKey: 'mod-legacy', modName: '遗留模块',
    });
    // 目录也不知道这份文档：内部 id 兜底保留（fail-soft）。
    expect(groupOf(legacy, {}, 'zh').docName).toBe('doc-legacy');
    // 实时坐标自带名称时优先（坐标解析是主通道，目录只补名）；坐标只带 id 时按字段补目录名。
    const coords: CoordMap = {
      r9: { documentId: 'doc-legacy', documentName: '需求侧改名', moduleId: 'mod-legacy', moduleName: '' },
    };
    expect(groupOf(legacy, coords, 'zh', names)).toEqual({
      docKey: 'doc-legacy', docName: '需求侧改名', modKey: 'mod-legacy', modName: '遗留模块',
    });
    // buildTree 用同一套名称渲染，分组键保持 id（勾选 / 展开态不随改名漂移）。
    const tree = buildTree([legacy], {}, 'zh', names);
    expect(
      tree.map((doc) => ({
        key: doc.key,
        name: doc.name,
        modules: doc.modules.map((mod) => ({ key: mod.key, name: mod.name })),
      })),
    ).toEqual([{ key: 'doc-legacy', name: '遗留需求文档', modules: [{ key: 'mod-legacy', name: '遗留模块' }] }]);
  });

  it('names the buckets with the bilingual copy', () => {
    expect(zh.pickGroupAll('登录需求')).toBe('选择「登录需求」下的全部用例');
    expect(en.pickGroupAll('Login')).toBe('Select all cases in "Login"');
    expect(zh.noDocument).not.toBe('');
    expect(en.noDocument).not.toBe('');
    expect(zh.noCaseModule).not.toBe('');
    expect(en.noCaseModule).not.toBe('');
  });
});

describe('resolveRequirementCoords (page-session cache and breaker)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    resetInteropSession();
  });

  it('resolves one deduplicated batch, caches it, and keeps known misses', async () => {
    const calls: string[][] = [];
    stubBridge(async (_pluginId, _exportName, payload) => {
      calls.push([...((payload as { requirementIds: string[] }).requirementIds)]);
      // 真实提供方形状：{ok, items, missing}（此前误解析成 {coords} 导致坐标层整体失效）。
      return {
        items: [
          { id: 'r1', ...COORDS.r1 },
          { id: 'r6', ...COORDS.r6 },
          { id: 'r7', ...COORDS.r7 },
        ],
        missing: ['r2', 'r5'],
      };
    });
    const first = await resolveRequirementCoords(['r1', 'r2', 'r5', 'r6', 'r7', 'r1']);
    expect(calls).toEqual([['r1', 'r2', 'r5', 'r6', 'r7']]);
    expect((first.r1 as ReqCoords | null)?.documentName).toBe('登录需求');
    expect(first.r2).toBeNull();
    // The ids are now known: resolving them again sends nothing.
    const second = await resolveRequirementCoords(['r1', 'r2']);
    expect(calls).toEqual([['r1', 'r2', 'r5', 'r6', 'r7']]);
    expect(second.r2).toBeNull();
  });

  it('stops asking after a permanent interop error, snapshot stays the fallback', async () => {
    const calls: string[][] = [];
    stubBridge(async (_pluginId, _exportName, payload) => {
      calls.push([...((payload as { requirementIds: string[] }).requirementIds)]);
      throw Object.assign(new Error('boom'), { code: 'plugin_denied_by_project' });
    });
    const first = await resolveRequirementCoords(['r1']);
    expect(calls).toHaveLength(1);
    // 断路后请求过的 id 统一回落 null（共享实现的视图语义：解析不到 = null）。
    expect(first.r1).toBeNull();
    // The breaker tripped: even a fresh id sends no request this page session.
    await resolveRequirementCoords(['r9']);
    expect(calls).toHaveLength(1);
    expect(groupOf(ITEMS[0], {}, 'zh').docName).toBe('未关联文档');
  });

  it('keeps retrying other ids after a transient error', async () => {
    const calls: string[][] = [];
    stubBridge(async (_pluginId, _exportName, payload) => {
      calls.push([...((payload as { requirementIds: string[] }).requirementIds)]);
      throw Object.assign(new Error('boom'), { code: 'timeout' });
    });
    await resolveRequirementCoords(['r1']);
    await resolveRequirementCoords(['r9']);
    expect(calls).toEqual([['r1'], ['r9']]);
  });
});
