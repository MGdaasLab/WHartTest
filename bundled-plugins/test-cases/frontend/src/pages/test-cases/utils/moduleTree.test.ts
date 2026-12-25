import { describe, expect, it } from 'vitest';
import type { ReqSnapshot } from '../../../types';
import {
  buildModuleDirTree,
  buildModuleTreeSelectData,
  collectModulePoints,
  flattenModulePaths,
  keepSingleDirectory,
  matchModuleTreeNode,
  moduleSelectionOf,
  moduleSelectionPayload,
  moduleTreeHasMatch,
  requirementPointValue,
  sameModuleSelection,
  splitModuleEntriesByRequirementModules,
  normalizeModulePath,
  subtreeCaseCount,
} from './moduleTree';

describe('moduleTree helpers', () => {
  it('normalizes module paths with the " / " separator', () => {
    expect(normalizeModulePath(' 项目/子 ')).toBe('项目 / 子');
    expect(normalizeModulePath('项目\\子\\孙')).toBe('项目 / 子 / 孙');
    expect(normalizeModulePath('  其他   模块 ')).toBe('其他 模块');
    expect(normalizeModulePath(' / / ')).toBe('');
    expect(normalizeModulePath(null)).toBe('');
  });

  it('builds nested directories with implicit parents and subtree totals, sorted by locale', () => {
    const tree = buildModuleDirTree(
      [
        { name: '项目 / 子', count: 2 },
        { name: '项目 / 子 / 孙', count: 1 },
        { name: '其他', count: 3 },
        { name: '支付 / 回调', count: 0 },
      ],
      'zh',
    );
    expect(tree.map((node) => node.name)).toEqual(['其他', '项目', '支付']);
    const project = tree.find((node) => node.name === '项目')!;
    expect(project.count).toBe(0);
    expect(project.total).toBe(3);
    expect(project.children[0].path).toBe('项目 / 子');
    expect(project.children[0].count).toBe(2);
    expect(project.children[0].total).toBe(3);
    expect(project.children[0].children[0].path).toBe('项目 / 子 / 孙');
    const pay = tree.find((node) => node.name === '支付')!;
    expect(pay.children[0].path).toBe('支付 / 回调');
    expect(pay.total).toBe(0);
  });

  it('builds the 未关联需求 group with nested directories and full-path values', () => {
    const data = buildModuleTreeSelectData(
      ['项目 / 子', '项目 / 子 / 孙', '其他', ' 支付 / 回调 '],
      'zh',
      [],
      '未关联需求',
    );
    expect(data).toHaveLength(1);
    const group = data[0];
    expect(group.title).toBe('未关联需求');
    expect(group.selectable).toBe(false);
    const children = group.children!;
    expect(children.map((node) => node.title)).toEqual(['其他', '项目', '支付']);
    const project = children.find((node) => node.title === '项目')!;
    expect(project.value).toBe('项目');
    expect(project.path).toBe('项目');
    expect(project.children?.map((node) => node.title)).toEqual(['子']);
    const child = project.children![0];
    expect(child.value).toBe('项目 / 子');
    expect(child.children?.map((node) => node.title)).toEqual(['孙']);
    expect(child.children![0].path).toBe('项目 / 子 / 孙');
    expect(children.find((node) => node.title === '支付')?.children?.[0].value).toBe('支付 / 回调');
    // Only last-level directories are selectable; a directory with children just expands.
    expect(children.map((node) => [node.title, node.selectable])).toEqual([
      ['其他', undefined],
      ['项目', false],
      ['支付', false],
    ]);
    expect(child.selectable).toBe(false);
    expect(child.children![0].selectable).toBeUndefined();
  });

  it('groups requirement functional modules under document categories without unlinked duplication', () => {
    const docs = [
      {
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [
          { moduleId: 'm1', moduleName: '8.1 项目管理' },
          { moduleId: 'm2', moduleName: '9.1 用户管理' },
        ],
      },
      { documentId: 'doc-empty', documentName: '空文档', modules: [] },
    ];
    const data = buildModuleTreeSelectData(
      ['8.1 项目管理', '3额', '8.1 项目管理 / 子模块'],
      'zh',
      docs,
      '未关联需求',
    );
    expect(data.map((node) => [node.title, node.selectable])).toEqual([
      ['需求文档A', false],
      ['未关联需求', false],
    ]);
    const doc = data[0];
    expect(doc.children!.map((node) => node.value)).toEqual(['8.1 项目管理', '9.1 用户管理']);
    // A nested custom module under a requirement functional module attaches below it, which
    // turns the functional module into an expanding row.
    expect(doc.children![0].children?.map((node) => node.title)).toEqual(['子模块']);
    expect(doc.children![0].selectable).toBe(false);
    // A functional module without any child is a last-level row, selected by its module name.
    expect(doc.children![1].selectable).toBeUndefined();
    const unlinked = data[1];
    expect(unlinked.children!.map((node) => node.title)).toEqual(['3额']);
  });

  it('lists requirement points as the selectable rows of their functional module', () => {
    const docs = [{
      documentId: 'doc-1',
      documentName: '需求文档A',
      modules: [
        {
          moduleId: 'm1',
          moduleName: '8.1 项目管理',
          requirements: [
            { id: 'r1', code: 'REQ-1', title: '项目列表' },
            { id: 'r2', code: 'REQ-2', title: '新建项目' },
            { id: 'r-gone', code: 'REQ-3', title: '已删除的点', changeTag: 'deleted' },
          ],
        },
        { moduleId: 'm2', moduleName: '9.1 用户管理' },
      ],
    }];
    const data = buildModuleTreeSelectData([], 'zh', docs, '未关联需求');
    const [project, user] = data[0].children!;
    // The functional module only expands once it holds requirement points.
    expect(project.selectable).toBe(false);
    expect(project.children!.map((node) => node.title)).toEqual(['项目列表', '新建项目']);
    const [list, create] = project.children!;
    expect(list).toMatchObject({
      value: requirementPointValue('r1'),
      path: '项目列表',
      title: '项目列表',
      requirement: {
        id: 'r1', code: 'REQ-1', title: '项目列表',
        documentId: 'doc-1', documentName: '需求文档A', moduleId: 'm1', moduleName: '8.1 项目管理',
      },
    });
    expect(list.selectable).toBeUndefined();
    expect(create.requirement?.id).toBe('r2');
    expect(user.selectable).toBeUndefined();
    expect(collectModulePoints(data).size).toBe(2);
    // A deleted point never becomes reachable by typing.
    expect(moduleTreeHasMatch(data, '已删除的点')).toBe(false);
  });

  it('keeps listing the requirement points of a later document that reuses a module name', () => {
    const docs = [
      { documentId: 'doc-1', documentName: '文档一', modules: [{ moduleId: 'a', moduleName: '通用' }] },
      { documentId: 'doc-2', documentName: '文档二', modules: [
        { moduleId: 'b', moduleName: '通用', requirements: [{ id: 'r1', code: '', title: '文档二的通用点' }] },
        { moduleId: 'c', moduleName: '通用' },
      ] },
    ];
    const data = buildModuleTreeSelectData([], 'zh', docs, '未关联需求');
    expect(data.map((node) => node.title)).toEqual(['文档一', '文档二']);
    // The case stores the module name, so only the first 通用 is selected by it.
    expect(data[0].children).toMatchObject([{ value: '通用', path: '通用', title: '通用' }]);
    expect(data[0].children![0].selectable).toBeUndefined();
    // The second one keeps its points reachable under a key of its own; the third has none and
    // is still dropped.
    const [second, third] = data[1].children!;
    expect(second).toMatchObject({
      value: '__mod__:doc-2:b', title: '通用', selectable: false,
      children: [{ value: '__req__:r1', requirement: { moduleName: '通用', documentId: 'doc-2' } }],
    });
    expect(third).toBeUndefined();
    // Typing finds the rows by what they show, never by a synthetic key.
    expect(moduleTreeHasMatch(data, '通用')).toBe(true);
    expect(moduleTreeHasMatch(data, '__mod__:doc-2:b')).toBe(false);
  });

  it('seeds linked requirement points the catalog does not list', () => {
    const docs = [{
      documentId: 'doc-1',
      documentName: '需求文档A',
      modules: [{ moduleId: 'm1', moduleName: '登录模块', requirements: [{ id: 'r1', code: '', title: '登录成功' }] }],
    }];
    const linked: ReqSnapshot[] = [
      // Same point as the catalog: nothing is seeded twice.
      { id: 'r1', code: 'REQ-1', title: '登录成功', documentId: 'doc-1', moduleName: '登录模块' },
      // Same document and module, a point the catalog dropped (deleted on the requirement side).
      {
        id: 'r2', code: 'REQ-2', title: '旧的登录点', documentId: 'doc-1',
        documentName: '需求文档A', moduleId: 'm1', moduleName: '登录模块',
        change: { state: 'deleted' },
      },
      // A document of another project version: its own rows, built from the snapshot.
      { id: 'r3', code: 'REQ-3', title: '旧版需求', documentId: 'doc-9', documentName: '旧版文档', moduleId: 'm9', moduleName: '旧模块' },
      // No coordinates at all: the fallback rows.
      { id: 'r4', code: 'REQ-4', title: '无坐标需求' },
    ];
    const data = buildModuleTreeSelectData([], 'zh', docs, '未关联需求', {
      linked, noDocument: '未关联文档', noModule: '未分配模块',
    });
    expect(data.map((node) => [node.title, node.selectable])).toEqual([
      ['需求文档A', false],
      ['旧版文档', false],
      ['未关联文档', false],
    ]);
    const [current, old, fallback] = data;
    expect(current.children![0].children!.map((node) => node.title)).toEqual(['登录成功', '旧的登录点']);
    // The seeded point keeps its snapshot, change mark included.
    expect(collectModulePoints(data).get(requirementPointValue('r2'))).toMatchObject({
      id: 'r2', change: { state: 'deleted' },
    });
    const [oldModule] = old.children!;
    expect(oldModule).toMatchObject({ title: '旧模块', selectable: false });
    expect(oldModule.children!.map((node) => node.value)).toEqual([requirementPointValue('r3')]);
    expect(fallback.children![0].children!.map((node) => node.title)).toEqual(['无坐标需求']);
    // Seeded module keys stay unique.
    expect(data[0].children![0].value).toBe('登录模块');
    expect(oldModule.value).not.toBe(oldModule.path);
  });

  it('matches rows by path, title, code and "module / title", ignoring case', () => {
    const dir = { value: '项目 / 子', path: '项目 / 子', title: '子' };
    const point = {
      value: requirementPointValue('r1'),
      path: '项目列表',
      title: '项目列表',
      requirement: { id: 'r1', code: 'REQ-10', title: '项目列表', moduleName: '8.1 项目管理' },
    };
    expect(matchModuleTreeNode('', dir)).toBe(true);
    expect(matchModuleTreeNode('项目', dir)).toBe(true);
    expect(matchModuleTreeNode('子', dir)).toBe(true);
    expect(matchModuleTreeNode('其他', dir)).toBe(false);
    expect(matchModuleTreeNode('项目 / 子', dir)).toBe(true);
    expect(matchModuleTreeNode('req-10', point)).toBe(true);
    expect(matchModuleTreeNode('项目管理 / 项目', point)).toBe(true);
    expect(matchModuleTreeNode('新建', point)).toBe(false);
    expect(matchModuleTreeNode('登录', undefined)).toBe(false);

    // A search that keeps no row at all is what the editor replaces with its empty state.
    const doc = { value: '__doc__:doc-1', path: '文档', title: '文档', selectable: false, children: [point] };
    expect(moduleTreeHasMatch([dir, doc], '')).toBe(true);
    expect(moduleTreeHasMatch([dir, doc], ' REQ-10 ')).toBe(true);
    expect(moduleTreeHasMatch([dir, doc], '文档')).toBe(true);
    expect(moduleTreeHasMatch([dir, doc], '其他')).toBe(false);
    expect(moduleTreeHasMatch([], '其他')).toBe(false);
  });

  it('derives the stored module and links from a selection and back', () => {
    const points = new Map<string, ReqSnapshot>([
      ['__req__:r1', { id: 'r1', code: '', title: '登录成功', moduleName: '登录模块' }],
      ['__req__:r2', { id: 'r2', code: '', title: '退出登录', moduleName: '登录模块' }],
      ['__req__:r3', { id: 'r3', code: '', title: '用户查询', moduleName: '用户管理' }],
    ]);
    // Points link their requirements; the module is the module of the first selected point in
    // tree-row order, whatever order the selection array has.
    expect(moduleSelectionPayload(['__req__:r1', '__req__:r3'], points)).toEqual({
      module: '登录模块',
      requirements: [points.get('__req__:r1'), points.get('__req__:r3')],
    });
    expect(moduleSelectionPayload(['__req__:r3', '__req__:r1'], points)).toEqual({
      module: '登录模块',
      requirements: [points.get('__req__:r1'), points.get('__req__:r3')],
    });
    // A selected directory is the module, wherever it sits in the selection.
    expect(moduleSelectionPayload(['__req__:r3', '回归测试'], points)).toEqual({
      module: '回归测试',
      requirements: [points.get('__req__:r3')],
    });
    expect(moduleSelectionPayload(['回归测试', '__req__:r1', '__req__:r1'], points)).toEqual({
      module: '回归测试',
      requirements: [points.get('__req__:r1')],
    });
    expect(moduleSelectionPayload([], points)).toEqual({ module: '', requirements: [] });
    expect(moduleSelectionPayload(['回归测试'], points)).toEqual({ module: '回归测试', requirements: [] });
    // A point row the tree no longer has never degrades into module text.
    expect(moduleSelectionPayload(['__req__:gone'], points)).toEqual({ module: '', requirements: [] });

    expect(sameModuleSelection(['__req__:r2', '__req__:r1'], ['__req__:r1', '__req__:r2'])).toBe(true);
    expect(sameModuleSelection(['__req__:r1'], ['__req__:r1', '__req__:r2'])).toBe(false);
    expect(sameModuleSelection(['__req__:r1'], ['回归测试'])).toBe(false);
    expect(sameModuleSelection(undefined, [])).toBe(true);

    // A point already carries its module: the stored module is only a selection of its own when
    // no linked point sits in it.
    const point = (id: string, moduleName = '登录模块'): ReqSnapshot => ({ id, code: '', title: id, moduleName });
    expect(moduleSelectionOf({ module: '登录模块', requirements: [point('r1'), point('r2')] }))
      .toEqual(['__req__:r1', '__req__:r2']);
    expect(moduleSelectionOf({ module: ' 登录模块 ', requirements: [point('r1')] })).toEqual(['__req__:r1']);
    expect(moduleSelectionOf({ module: '登录 模块', requirements: [point('r1')] }))
      .toEqual(['__req__:r1', '登录 模块']);
    expect(moduleSelectionOf({ module: '回归 / 测试', requirements: [point('r1')] }))
      .toEqual(['__req__:r1', '回归 / 测试']);
    expect(moduleSelectionOf({ module: '登录模块', requirements: [point('r1', '用户管理')] }))
      .toEqual(['__req__:r1', '登录模块']);
    expect(moduleSelectionOf({ module: '', requirements: [] })).toEqual([]);
    expect(moduleSelectionOf({ module: '', requirements: [point('r1'), point('r1')] })).toEqual(['__req__:r1']);
  });

  it('keeps a single directory in the selection and lets points accumulate', () => {
    expect(keepSingleDirectory(['__req__:r1'], [])).toEqual(['__req__:r1']);
    expect(keepSingleDirectory(['回归测试', '__req__:r1'], ['回归测试'])).toEqual(['回归测试', '__req__:r1']);
    // Picking another directory replaces the one selected before.
    expect(keepSingleDirectory(['回归测试', '__req__:r1', '冒烟'], ['回归测试', '__req__:r1']))
      .toEqual(['__req__:r1', '冒烟']);
    expect(keepSingleDirectory(['__req__:r1', '__req__:r2'], ['__req__:r1'])).toEqual(['__req__:r1', '__req__:r2']);
    expect(keepSingleDirectory(undefined, [])).toEqual([]);
  });

  it('lists all paths including implicit parents and counts subtree cases exactly', () => {
    const entries = [
      { name: '项目 / 子', count: 2 },
      { name: '项目 / 子 / 孙', count: 1 },
      { name: '项目中 / 子', count: 9 },
      { name: '其他', count: 3 },
    ];
    const paths = flattenModulePaths(buildModuleDirTree(entries, 'zh'));
    expect(paths).toContain('项目');
    expect(paths).toContain('项目 / 子');
    expect(paths).toContain('项目 / 子 / 孙');
    expect(subtreeCaseCount(entries, '项目')).toBe(3);
    expect(subtreeCaseCount(entries, '项目 / 子')).toBe(3);
    expect(subtreeCaseCount(entries, '项目 / 子 / 孙')).toBe(1);
    expect(subtreeCaseCount(entries, '其他')).toBe(3);
    expect(subtreeCaseCount(entries, '不存在')).toBe(0);
  });

  it('splits module entries by requirement functional modules (WHTEST-2254)', () => {
    const entries = [
      { name: '登录模块', count: 1 },
      { name: '登录模块 / 子目录', count: 2 },
      { name: '登录模块扩展', count: 4 },
      { name: '其他 / 目录', count: 3 },
    ];
    const split = splitModuleEntriesByRequirementModules(entries, [' 登录模块 ']);
    // The exact module name and its subtree attach; a longer name that merely starts with the
    // module name stays unlinked, and paths normalize before matching.
    expect(split.attached.get('登录模块')).toEqual([
      { name: '登录模块', count: 1 },
      { name: '登录模块 / 子目录', count: 2 },
    ]);
    expect(split.rest.map((entry) => entry.name)).toEqual(['登录模块扩展', '其他 / 目录']);
    // The longest matching module name wins when names nest.
    const nested = splitModuleEntriesByRequirementModules(
      [{ name: 'A / B / C', count: 1 }],
      ['A', 'A / B'],
    );
    expect(nested.attached.get('A / B')).toEqual([{ name: 'A / B / C', count: 1 }]);
    expect(nested.attached.has('A')).toBe(false);
    // Duplicate paths keep one entry; empty module names match nothing.
    const dup = splitModuleEntriesByRequirementModules(
      [
        { name: 'X', count: 1 },
        { name: 'X', count: 5 },
        { name: 'Y', count: 2 },
      ],
      ['X'],
    );
    expect(dup.attached.get('X')).toEqual([{ name: 'X', count: 1 }]);
    expect(dup.rest).toEqual([{ name: 'Y', count: 2 }]);
    expect(splitModuleEntriesByRequirementModules(entries, []).rest).toHaveLength(4);
  });
});
