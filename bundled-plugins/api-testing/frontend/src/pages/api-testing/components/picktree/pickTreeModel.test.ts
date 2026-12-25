/**
 * 选择器目录树构建器的行为钉子（WHTEST-2357）：目录分组与排序、无目录整组、挂接接口
 * 子组、悬空 / 未挂接口用例直排目录下、级联映射（目录 → 叶子、接口 → 用例）、全量触顶
 * 提示行与 AppTree 内置搜索的 searchText。三个消费方（AI 生成、套件挑选、场景添加步骤）
 * 共用这套结构，键位漂移在这里拦下。
 */
import { describe, expect, it } from 'vitest';
import { buildApiPickTree, buildCasePickTree, type PickCaseRow } from './pickTreeModel';
import type { ApiRow } from '../apiTreeModel';

const api = (id: string, name: string, method: string, path: string, module: string): ApiRow => ({
  id,
  name,
  method,
  path,
  module,
});

const caseRow = (id: string, over: Partial<PickCaseRow> = {}): PickCaseRow => ({
  id,
  name: `用例${id}`,
  method: 'GET',
  path: '/x',
  ...over,
});

describe('buildApiPickTree', () => {
  it('groups apis into nested directories sorted by the locale, with cascade maps', () => {
    const items = [
      api('a2', '乙接口', 'POST', '/b', '服务/表格'),
      api('a1', '甲接口', 'GET', '/a', '服务/表格'),
      api('a3', '丙接口', 'DELETE', '/c', '登录'),
    ];
    const tree = buildApiPickTree(items, ['服务/表格', '登录'], '', 'zh', items.length);
    // 目录按 zh 拼音序：登(deng) < 服(fu)；多级路径摊成 服务 → 服务/表格 两层。
    expect(tree.nodes.map((node) => String(node.key))).toEqual(['d:登录', 'd:服务']);
    const fu = tree.nodes[1].children?.find((node) => String(node.key) === 'd:服务/表格');
    // 目录内保持取数行序（updated_at DESC），叶子键带 a: 前缀。
    expect(fu?.children?.map((node) => String(node.key))).toEqual(['a:a2', 'a:a1']);
    expect(tree.dirLeafIds.get('服务/表格')).toEqual(['a2', 'a1']);
    expect(tree.dirLeafIds.get('服务')).toEqual(['a2', 'a1']);
    expect(tree.dirLeafIds.get('登录')).toEqual(['a3']);
    expect(tree.allDirKeys).toEqual(expect.arrayContaining(['d:登录', 'd:服务', 'd:服务/表格']));
    expect(tree.apiLeafIds.size).toBe(0);
    // 目录 meta 计数 = 子树内接口数；接口 meta 供行渲染取名称 / 方法。
    expect(tree.meta.get('d:服务')).toMatchObject({ kind: 'dir', name: '服务', count: 2 });
    expect(tree.meta.get('a:a1')).toMatchObject({ kind: 'api' });
  });

  it('puts apis without a module into one trailing ungrouped group', () => {
    const tree = buildApiPickTree([api('a1', '裸接口', 'GET', '/x', '')], [], '', 'zh', 1);
    expect(tree.nodes.map((node) => String(node.key))).toEqual(['d:']);
    expect(tree.dirLeafIds.get('')).toEqual(['a1']);
  });

  it('appends the truncated hint row when the fetch hit the cap', () => {
    const items = [api('a1', '接口', 'GET', '/x', '')];
    const tree = buildApiPickTree(items, [], '', 'zh', 2500);
    expect(String(tree.nodes[tree.nodes.length - 1]?.key)).toBe('trunc:root');
    expect(tree.meta.get('trunc:root')).toMatchObject({ kind: 'truncated', total: 2500 });
    const uncapped = buildApiPickTree(items, [], '', 'zh', 1);
    expect(uncapped.nodes.some((node) => String(node.key) === 'trunc:root')).toBe(false);
  });

  it('gives every node a searchText so the built-in search can match titles', () => {
    const tree = buildApiPickTree([api('a1', '登录接口', 'GET', '/login', '用户')], [], '', 'zh', 1);
    const leaf = tree.nodes[0].children?.[0] as { searchText?: string } | undefined;
    expect(String(leaf?.searchText)).toContain('登录接口');
    expect(String(leaf?.searchText)).toContain('/login');
    expect(String(tree.nodes[0].searchText)).toContain('用户');
  });
});

describe('buildCasePickTree', () => {
  it('groups cases by directory then by the linked api, loose cases fall under the directory', () => {
    const rows: PickCaseRow[] = [
      caseRow('c1', { module: '登录', apiId: 'a1', apiName: '登录接口' }),
      caseRow('c2', { module: '登录', apiId: 'a1', apiName: '登录接口' }),
      // 挂接的接口已不在（apiName 空）：不建子组，用例直接排在目录下。
      caseRow('c3', { module: '登录', apiId: 'a9', apiName: '' }),
      // 未挂接口的用例同样直排。
      caseRow('c4', { module: '登录', apiId: null }),
      caseRow('c5', { module: '', apiId: undefined }),
    ];
    const tree = buildCasePickTree(rows, ['登录'], '', 'zh', rows.length);
    expect(tree.nodes.map((node) => String(node.key))).toEqual(['d:登录', 'd:']);
    const dir = tree.nodes[0];
    // 目录内：接口子组在前（a: 键），悬空 / 未挂用例随后（c: 键）。
    expect(dir.children?.map((node) => String(node.key))).toEqual(['a:a1', 'c:c3', 'c:c4']);
    const apiGroup = dir.children?.[0];
    expect(apiGroup?.children?.map((node) => String(node.key))).toEqual(['c:c1', 'c:c2']);
    expect(tree.apiLeafIds.get('a1')).toEqual(['c1', 'c2']);
    expect(tree.dirLeafIds.get('登录')).toEqual(['c3', 'c4', 'c1', 'c2']);
    expect(tree.dirLeafIds.get('')).toEqual(['c5']);
    // 接口子组 meta 只带组名（brief 行没有接口定义的方法徽标）。
    expect(tree.meta.get('a:a1')).toMatchObject({ kind: 'api', item: { id: 'a1', name: '登录接口' } });
    expect(tree.meta.get('d:登录')).toMatchObject({ kind: 'dir', count: 4 });
    expect(tree.meta.get('c:c1')).toMatchObject({ kind: 'case' });
  });

  it('appends the truncated hint row for capped fetches', () => {
    const rows = [caseRow('c1', { module: '登录', apiId: 'a1', apiName: '接口' })];
    const tree = buildCasePickTree(rows, ['登录'], '', 'zh', 2001);
    expect(String(tree.nodes[tree.nodes.length - 1]?.key)).toBe('trunc:root');
  });
});
