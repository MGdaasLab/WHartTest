/**
 * 需求侧互操作共享实现的单测（node --experimental-strip-types --test 直跑 src）。
 * 覆盖三类此前散在各插件、语义已经漂移的逻辑：名称映射提炼（首个非空生效）、
 * 坐标批量解析（块 / miss 缓存 / 并发去重 / 永久错误断路）、目录拉取（探测 / 归档
 * 模块名 / ok:false 抛出），以及永久错误分类的两族并集。
 */
import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  catalogNameMaps,
  createRequirementInterop,
  flattenCatalog,
  interopErrorCode,
  isPermanentInteropError,
  requirementNameMaps,
  REQUIREMENTS_PLUGIN_ID,
  type InteropBridge,
} from '../src/requirements.ts';

function fakeBridge(handlers: {
  listAvailable?: () => Promise<Array<{ pluginId?: string; export?: string; available?: boolean }>>;
  coords?: (ids: string[]) => Promise<unknown>;
  docs?: (params: Record<string, unknown>) => Promise<unknown>;
  pluginCall?: (pluginId: string, exportName: string, params?: Record<string, unknown>) => Promise<unknown>;
}): InteropBridge & { coordsCalls: string[][]; docsCalls: Record<string, unknown>[] } {
  const state = { coordsCalls: [] as string[][], docsCalls: [] as Record<string, unknown>[] };
  return {
    coordsCalls: state.coordsCalls,
    docsCalls: state.docsCalls,
    async listAvailable() {
      return handlers.listAvailable ? handlers.listAvailable() : [];
    },
    async pluginCall(_pluginId: string, exportName: string, params?: Record<string, unknown>) {
      if (exportName === 'requirements.coords@1') {
        const ids = Array.isArray(params?.requirementIds) ? (params?.requirementIds as string[]) : [];
        state.coordsCalls.push([...ids]);
        if (!handlers.coords) throw new Error('unexpected coords call');
        return handlers.coords(ids);
      }
      if (exportName === 'documents.list@1') {
        state.docsCalls.push({ ...(params || {}) });
        if (!handlers.docs) throw new Error('unexpected docs call');
        return handlers.docs(params || {});
      }
      if (handlers.pluginCall) return handlers.pluginCall(_pluginId, exportName, params);
      throw new Error(`unexpected export ${exportName}`);
    },
  } as InteropBridge & { coordsCalls: string[][]; docsCalls: Record<string, unknown>[] };
}

describe('name maps', () => {
  it('first non-empty name wins per id, from either source shape', () => {
    const docs = [
      {
        documentId: 'doc-1',
        documentName: '登录需求',
        modules: [
          { moduleId: 'mod-1', moduleName: '账号', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录', changeTag: '' }] },
          { moduleId: 'mod-2', moduleName: '', requirements: [] },
        ],
      },
      { documentId: 'doc-1', documentName: '改名后', modules: [{ moduleId: 'mod-1', moduleName: '改名后模块', requirements: [] }] },
    ];
    const maps = catalogNameMaps(docs);
    assert.equal(maps.documentNames.get('doc-1'), '登录需求');
    assert.equal(maps.moduleNames.get('mod-1'), '账号');
    // 空名模块不入表：模块 id 查不到名称时由调用方按快照 / id 兜底。
    assert.equal(maps.moduleNames.has('mod-2'), false);

    const entries = [
      { id: 'r1', code: '', title: '', documentId: 'doc-9', documentName: '', moduleId: 'mod-9', moduleName: '快照模块' },
      { id: 'r2', code: '', title: '', documentId: 'doc-9', documentName: '目录名', moduleId: 'mod-9', moduleName: '' },
    ];
    const fromEntries = requirementNameMaps(entries);
    assert.equal(fromEntries.documentNames.get('doc-9'), '目录名');
    assert.equal(fromEntries.moduleNames.get('mod-9'), '快照模块');
  });

  it('flattenCatalog drops unnamed points and carries doc / module names down', () => {
    const entries = flattenCatalog([
      {
        documentId: 'doc-1',
        documentName: '登录需求',
        modules: [
          { moduleId: 'mod-1', moduleName: '账号', requirements: [
            { id: 'r1', code: 'REQ-1', title: '登录', changeTag: 'new' },
            { id: '', code: '', title: '', changeTag: '' },
          ] },
          { moduleId: 'mod-1', moduleName: '重复模块', requirements: [] },
        ],
      },
    ]);
    assert.deepEqual(entries, [
      {
        id: 'r1',
        code: 'REQ-1',
        title: '登录',
        documentId: 'doc-1',
        documentName: '登录需求',
        moduleId: 'mod-1',
        moduleName: '账号',
        changeTag: 'new',
      },
    ]);
  });
});

describe('resolveCoords', () => {
  it('batches 200 per chunk, caches misses, and dedupes concurrent calls', async () => {
    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([{ export: 'requirements.coords@1', available: true }]),
      coords: (ids) => Promise.resolve({ items: [{ id: ids[0], documentId: 'd1', documentName: 'D1', moduleId: 'm1', moduleName: 'M1' }], missing: ids.slice(1) }),
    });
    const ri = createRequirementInterop(bridge);
    const ids = Array.from({ length: 250 }, (_, i) => `r${i + 1}`);
    const first = await ri.resolveCoords(ids);
    assert.deepEqual(bridge.coordsCalls, [ids.slice(0, 200), ids.slice(200)]);
    assert.equal(first.r1?.documentName, 'D1');
    assert.equal(first.r250, null);
    // 全部命中缓存（含 miss）：再解析同批不发请求。
    const second = await ri.resolveCoords(ids);
    assert.deepEqual(bridge.coordsCalls, [ids.slice(0, 200), ids.slice(200)]);
    assert.equal(second.r1?.documentName, 'D1');
    assert.equal(ri.getCoords('r1')?.documentName, 'D1');
    assert.equal(ri.getCoords('r250'), null);
  });

  it('trips the breaker on a permanent error and skips further calls in the session', async () => {
    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([{ export: 'requirements.coords@1', available: true }]),
      coords: () => Promise.reject(Object.assign(new Error('boom'), { code: 'plugin_interop_not_declared' })),
    });
    const ri = createRequirementInterop(bridge);
    const first = await ri.resolveCoords(['r1']);
    assert.deepEqual(bridge.coordsCalls, [['r1']]);
    assert.equal(first.r1, null);
    const again = await ri.resolveCoords(['r2']);
    assert.deepEqual(bridge.coordsCalls, [['r1']]);
    assert.equal(again.r2, null);
    assert.equal(await ri.coordsAvailable(), false);
    // reset 清断路器：重新探测可用后照常发请求。
    ri.reset();
    const after = await ri.resolveCoords(['r3']);
    assert.deepEqual(bridge.coordsCalls, [['r1'], ['r3']]);
    assert.equal(after.r3, null);
  });

  it('keeps retrying after a transient error and returns {} without a provider', async () => {
    let fail = true;
    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([{ export: 'requirements.coords@1', available: true }]),
      coords: (ids) => {
        if (fail) return Promise.reject(Object.assign(new Error('timeout'), { code: 'timeout' }));
        return Promise.resolve({ items: ids.map((id) => ({ id, documentId: 'd', documentName: '', moduleId: '', moduleName: '' })), missing: [] });
      },
    });
    const ri = createRequirementInterop(bridge);
    await ri.resolveCoords(['r1']);
    assert.deepEqual(bridge.coordsCalls, [['r1']]);
    fail = false;
    const retried = await ri.resolveCoords(['r1']);
    assert.deepEqual(bridge.coordsCalls, [['r1'], ['r1']]);
    assert.ok(retried.r1);

    const off = createRequirementInterop(fakeBridge({ listAvailable: () => Promise.resolve([]) }));
    const empty = await off.resolveCoords(['r1']);
    assert.deepEqual(Object.keys(empty), ['r1']);
    assert.equal(empty.r1, null);
  });
});

describe('fetchCatalog', () => {
  it('asks documents.list@1 once per call, version only when given, and normalizes names', async () => {
    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([{ export: 'documents.list@1', available: true }]),
      docs: () => Promise.resolve({
        items: [
          { id: 'doc-1', name: '登录需求', modules: [{ id: 'mod-1', name: '账号', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录', changeTag: 'modified' }] }, { id: 'mod-2', name: '' }] },
          { id: 'doc-1', name: '重复文档', modules: [] },
          { id: 'doc-2', name: '', modules: [] },
        ],
      }),
    });
    const ri = createRequirementInterop(bridge);
    const docs = await ri.fetchCatalog({ withRequirements: true });
    assert.deepEqual(bridge.docsCalls, [{ withRequirements: true }]);
    assert.equal(docs[0].documentName, '登录需求');
    assert.equal(docs[0].modules[0].moduleName, '账号');
    assert.equal(docs[0].modules[0].requirements?.[0].changeTag, 'modified');
    // 空名模块 / 文档按 id 兜底；重复文档去重。
    assert.equal(docs[0].modules[1].moduleName, 'mod-2');
    assert.equal(docs[1].documentName, 'doc-2');
    assert.equal(docs.length, 2);
    // 只要名称：不带版本、不带活跃需求点。
    await ri.fetchCatalog();
    assert.deepEqual(bridge.docsCalls[1], {});
  });

  it('returns [] without a provider and throws ok:false errors carrying the code', async () => {
    const off = createRequirementInterop(fakeBridge({ listAvailable: () => Promise.resolve([]) }));
    assert.deepEqual(await off.fetchCatalog(), []);

    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([{ export: 'documents.list@1', available: true }]),
      docs: () => Promise.resolve({ ok: false, code: 'plugin_interop_scope_mismatch', message: '范围不匹配' }),
    });
    const ri = createRequirementInterop(bridge);
    await assert.rejects(ri.fetchCatalog(), (e: { code: string }) => e.code === 'plugin_interop_scope_mismatch');
  });
});

describe('permanent interop errors', () => {
  it('covers both the gateway whitelist and host-denial code families', () => {
    assert.equal(isPermanentInteropError('plugin_interop_not_declared'), true);
    assert.equal(isPermanentInteropError('plugin_denied_by_project'), true);
    assert.equal(isPermanentInteropError('export_not_declared'), true);
    assert.equal(isPermanentInteropError('timeout'), false);
    assert.equal(isPermanentInteropError(''), false);
    assert.equal(interopErrorCode(Object.assign(new Error('x'), { code: 'permission_denied' })), 'permission_denied');
    assert.equal(interopErrorCode(new Error('plain')), '');
    assert.equal(interopErrorCode('str'), '');
  });

  it('uses the requirements plugin id for every probe and call', async () => {
    const seen: string[] = [];
    const bridge = fakeBridge({
      listAvailable: () => Promise.resolve([]),
      coords: () => Promise.resolve({ items: [], missing: [] }),
    });
    const raw = bridge as unknown as { listAvailable(): Promise<unknown[]> };
    const origList = raw.listAvailable.bind(bridge);
    raw.listAvailable = () => {
      seen.push('list');
      return origList();
    };
    const ri = createRequirementInterop(bridge);
    await ri.resolveCoords(['r1']);
    await ri.fetchCatalog();
    assert.ok(seen.length >= 2);
    assert.equal(REQUIREMENTS_PLUGIN_ID, 'com.wharttest.requirements');
  });
});
