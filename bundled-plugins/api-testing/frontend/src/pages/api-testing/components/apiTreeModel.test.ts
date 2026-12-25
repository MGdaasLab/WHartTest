/**
 * 接口树计数模型的行为钉子（WHTEST-2510）：接口页主树的计数徽标是接口用例数——取
 * `apis/list` 每行的 `itemCount`，目录按子树求和，不数接口条数（接口条数是另一个口径，
 * 选择器树仍在用）。
 */
import { describe, expect, it } from 'vitest';
import {
  buildDirectoryTree,
  caseCountOf,
  subtreeCaseCount,
  subtreeCount,
  type ApiRow,
  type DirNode,
} from './apiTreeModel';

const api = (id: string, module: string, itemCount?: number): ApiRow => {
  const row: ApiRow = { id, name: id, method: 'GET', path: `/${id}`, module };
  if (itemCount !== undefined) row.itemCount = itemCount;
  return row;
};

const child = (node: DirNode, name: string): DirNode => {
  const hit = node.children.get(name);
  if (!hit) throw new Error(`子目录未找到：${name}`);
  return hit;
};

describe('caseCountOf / subtreeCaseCount', () => {
  it('reads itemCount per api; a missing or invalid value counts as 0', () => {
    expect(caseCountOf(api('a1', '', 3))).toBe(3);
    expect(caseCountOf(api('a2', '', 0))).toBe(0);
    expect(caseCountOf(api('a3', ''))).toBe(0);
    expect(caseCountOf({ id: 'a4', name: 'a4', itemCount: 'x' })).toBe(0);
    expect(caseCountOf({ id: 'a5', name: 'a5', itemCount: -1 })).toBe(0);
  });

  it('sums case counts over the subtree instead of counting apis', () => {
    const items = [
      api('a1', '账号/登录', 2),
      api('a2', '账号/登录'),
      api('a3', '账号', 3),
      api('a4', '账号', 1),
      api('a5', '', 1),
    ];
    const { root, ungrouped } = buildDirectoryTree(items, ['账号/登录', '空目录'], '');
    const account = child(root, '账号');
    expect(subtreeCaseCount(child(account, '登录'))).toBe(2);
    // 父目录 = 自己名下的接口 + 子目录里的接口，按用例数求和。
    expect(subtreeCaseCount(account)).toBe(6);
    expect(subtreeCaseCount(child(root, '空目录'))).toBe(0);
    expect(ungrouped.reduce((sum, item) => sum + caseCountOf(item), 0)).toBe(1);
    // 接口条数是另一个口径（选择器树的目录计数），两者不混。
    expect(subtreeCount(account)).toBe(4);
  });
});
