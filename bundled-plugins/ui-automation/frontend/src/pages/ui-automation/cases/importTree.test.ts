/**
 * buildImportTree 纯函数单测（AI 生成弹窗导入清单的文档 → 模块两级分组）：
 * 顶层坐标两级组装且保持入参顺序；「未关联文档」「未分配」兜底组固定垫底；
 * 字段空串 / 空白视为无归属、名称缺省回退 id；条目顶层无坐标时回退关联需求快照
 * （requirements[]，顶层字段优先）；分组去重与名称升级；importTreeDocCount 计数口径；
 * 目录名兜底（names 映射：快照缺名称时按需求目录当前名称展示，目录名优先于快照旧名）。
 */
import { describe, expect, it } from 'vitest';
import type { ImportTreeDocGroup, InteropItem } from '../../../types';
import { buildImportTree, importTreeDocCount, importTreeNameMaps, interopCoords } from './shared';
import type { RequirementCatalogEntry } from './shared';

const LABELS = { noDocument: '未关联文档', unassigned: '未分配' };

const item = (id: string, extra: Record<string, unknown> = {}): InteropItem => ({
  id,
  code: 'TC-' + id,
  name: '用例' + id,
  ...extra,
});

const shapeOf = (tree: ImportTreeDocGroup[]) =>
  tree.map((doc) => ({
    documentId: doc.documentId,
    documentName: doc.documentName,
    items: doc.items.map((it) => it.id),
    modules: doc.modules.map((mod) => ({
      moduleId: mod.moduleId,
      moduleName: mod.moduleName,
      items: mod.items.map((it) => it.id),
    })),
  }));

describe('buildImportTree（导入清单文档 → 模块两级分组）', () => {
  it('按 documentId→moduleId 两级组装，分组与叶保持首见 / 入参顺序，key 为 doc:/#mod: 前缀', () => {
    const tree = buildImportTree([
      item('tc-1', { documentId: 'doc-1', documentName: '文档一', moduleId: 'mod-1', moduleName: '模块一' }),
      item('tc-2', { documentId: 'doc-1', documentName: '文档一', moduleId: 'mod-1', moduleName: '模块一' }),
      item('tc-3', { documentId: 'doc-1', documentName: '文档一', moduleId: 'mod-2', moduleName: '模块二' }),
      item('tc-4', { documentId: 'doc-2', documentName: '文档二', moduleId: 'mod-3', moduleName: '模块三' }),
    ], LABELS);
    expect(shapeOf(tree)).toEqual([
      {
        documentId: 'doc-1',
        documentName: '文档一',
        items: [],
        modules: [
          { moduleId: 'mod-1', moduleName: '模块一', items: ['tc-1', 'tc-2'] },
          { moduleId: 'mod-2', moduleName: '模块二', items: ['tc-3'] },
        ],
      },
      {
        documentId: 'doc-2',
        documentName: '文档二',
        items: [],
        modules: [{ moduleId: 'mod-3', moduleName: '模块三', items: ['tc-4'] }],
      },
    ]);
    expect(tree[0].key).toBe('doc:doc-1');
    expect(tree[0].modules[0].key).toBe('doc:doc-1#mod:mod-1');
  });

  it('兜底组固定垫底：无文档条目直挂「未关联文档」，有文档无模块落文档下「未分配」', () => {
    const tree = buildImportTree([
      item('tc-loose-1'),
      item('tc-2', { documentId: 'doc-1', documentName: '文档一', moduleId: 'mod-1', moduleName: '模块一' }),
      item('tc-orphan', { documentId: 'doc-1', documentName: '文档一' }),
      item('tc-loose-2', { documentId: '', moduleId: 'mod-x' }),
    ], LABELS);
    expect(shapeOf(tree)).toEqual([
      {
        documentId: 'doc-1',
        documentName: '文档一',
        items: [],
        modules: [
          { moduleId: 'mod-1', moduleName: '模块一', items: ['tc-2'] },
          { moduleId: '', moduleName: '未分配', items: ['tc-orphan'] },
        ],
      },
      { documentId: '', documentName: '未关联文档', items: ['tc-loose-1', 'tc-loose-2'], modules: [] },
    ]);
    // 兜底组 key 与常规组 key 不冲突（id 段为空串）。
    expect(tree[1].key).toBe('doc:');
    expect(tree[1].modules).toEqual([]);
  });

  it('字段空串 / 空白视为无归属；名称缺省回退 id，首见只带 id 时后续条目升级名称', () => {
    const tree = buildImportTree([
      item('tc-id-first', { documentId: 'doc-9' }),
      item('tc-id-named', { documentId: 'doc-9', documentName: '文档九', moduleId: 'mod-9' }),
      item('tc-blank', { documentId: '  ', moduleId: '   ', documentName: ' ', moduleName: '' }),
      item('tc-noname', { documentId: 'doc-8', moduleId: 'mod-8', moduleName: '' }),
    ], LABELS);
    expect(shapeOf(tree)).toEqual([
      {
        documentId: 'doc-9',
        documentName: '文档九',
        items: [],
        modules: [
          { moduleId: 'mod-9', moduleName: 'mod-9', items: ['tc-id-named'] },
          // 首见条目只带 documentId（无 moduleId）：落该文档的「未分配」兜底组。
          { moduleId: '', moduleName: '未分配', items: ['tc-id-first'] },
        ],
      },
      { documentId: 'doc-8', documentName: 'doc-8', items: [], modules: [{ moduleId: 'mod-8', moduleName: 'mod-8', items: ['tc-noname'] }] },
      // documentId 全空白才算无归属，落「未关联文档」兜底文档组。
      { documentId: '', documentName: '未关联文档', items: ['tc-blank'], modules: [] },
    ]);
  });

  it('顶层无坐标时回退关联需求快照（requirements[] 第一条带坐标者），顶层字段优先于快照', () => {
    // 顶层没有坐标：取第一条带文档 / 模块坐标的快照；前面的无坐标快照被跳过。
    const fromRefs = interopCoords(item('tc-1', {
      requirements: [
        { id: 'r0', code: 'REQ-0' },
        { id: 'r1', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A' },
      ],
    }));
    expect(fromRefs).toEqual({ documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A' });
    // 顶层字段存在（即便只有模块）：优先顶层，不回读快照。
    const topLevelWins = interopCoords(item('tc-2', {
      moduleId: 'mod-top',
      requirements: [{ id: 'r', documentId: 'doc-a', moduleId: 'mod-a' }],
    }));
    expect(topLevelWins).toEqual({ documentId: '', documentName: '', moduleId: 'mod-top', moduleName: '' });
    // 快照全部无坐标（旧快照空串）与没有 requirements 字段一样按无归属处理。
    const legacy = interopCoords(item('tc-3', { requirements: [{ id: 'r', documentId: '', moduleId: '' }] }));
    expect(legacy).toEqual({ documentId: '', documentName: '', moduleId: '', moduleName: '' });
    expect(interopCoords(item('tc-4'))).toEqual({ documentId: '', documentName: '', moduleId: '', moduleName: '' });
  });

  it('同组条目合并去重、空清单返回空树；importTreeDocCount 含兜底组与直挂叶', () => {
    expect(buildImportTree([], LABELS)).toEqual([]);
    const tree = buildImportTree([
      item('tc-1', { documentId: 'doc-1', moduleId: 'mod-1' }),
      item('tc-2', { documentId: 'doc-1', moduleId: 'mod-2' }),
      item('tc-3', { documentId: 'doc-1' }),
    ], LABELS);
    expect(importTreeDocCount(tree[0])).toBe(3);
    const loose = buildImportTree([item('tc-x'), item('tc-y')], LABELS);
    expect(importTreeDocCount(loose[0])).toBe(2);
  });
});

describe('buildImportTree 的目录名兜底（names 映射，快照缺名不再展示 doc-xxx）', () => {
  const catalogEntry = (overrides: Partial<RequirementCatalogEntry>): RequirementCatalogEntry => ({
    id: 'r', code: 'REQ-1', title: '需求',
    documentId: '', documentName: '', moduleId: '', moduleName: '',
    ...overrides,
  });
  const catalog: RequirementCatalogEntry[] = [
    catalogEntry({ id: 'r-1', documentId: 'doc-1', documentName: '用户文档', moduleId: 'mod-1', moduleName: '认证模块' }),
    catalogEntry({ id: 'r-2', documentId: 'doc-2', documentName: '文档二新名' }),
  ];

  it('快照只有 id（旧数据）：文档 / 模块名按需求目录的当前名称兜底展示', () => {
    const tree = buildImportTree([
      item('tc-1', { documentId: 'doc-1', moduleId: 'mod-1' }),
    ], LABELS, importTreeNameMaps(catalog));
    expect(shapeOf(tree)).toEqual([
      {
        documentId: 'doc-1',
        documentName: '用户文档',
        items: [],
        modules: [{ moduleId: 'mod-1', moduleName: '认证模块', items: ['tc-1'] }],
      },
    ]);
  });

  it('目录名优先于快照旧名（文档 / 模块改名后按目录显示），后续快照不回退旧名', () => {
    const names = importTreeNameMaps(catalog);
    const tree = buildImportTree([
      item('tc-1', { documentId: 'doc-1', documentName: '文档一旧名', moduleId: 'mod-1', moduleName: '认证旧名' }),
      item('tc-2', { documentId: 'doc-2', documentName: '文档二旧名' }),
    ], LABELS, names);
    const shape = shapeOf(tree);
    expect(shape[0].documentName).toBe('用户文档');
    expect(shape[0].modules[0].moduleName).toBe('认证模块');
    expect(shape[1].documentName).toBe('文档二新名');
  });

  it('目录缺失的 id 保持原兜底链（快照名 → id），后续条目带名升级仍生效', () => {
    const names = importTreeNameMaps(catalog);
    const shape = shapeOf(buildImportTree([
      item('tc-1', { documentId: 'doc-x', documentName: '快照名' }),
      item('tc-2', { documentId: 'doc-y' }),
      item('tc-3', { documentId: 'doc-y', documentName: '后续名' }),
    ], LABELS, names));
    const docNames = shape.map((doc) => doc.documentName);
    expect(docNames).toEqual(['快照名', '后续名']);
  });

  it('importTreeNameMaps：同 id 首个非空名称生效，空名条目不入表', () => {
    const maps = importTreeNameMaps([
      catalogEntry({ id: 'r-1', documentId: 'doc-1', documentName: '' }),
      catalogEntry({ id: 'r-2', documentId: 'doc-1', documentName: '后来名' }),
      catalogEntry({ id: 'r-3', documentId: 'doc-1', documentName: '第三名' }),
      catalogEntry({ id: 'r-4', moduleId: 'mod-1', moduleName: '  ' }),
    ]);
    expect(maps.documentNames.get('doc-1')).toBe('后来名');
    expect(maps.moduleNames.size).toBe(0);
    expect(importTreeNameMaps([]).documentNames.size).toBe(0);
  });
});