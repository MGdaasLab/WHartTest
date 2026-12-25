/**
 * buildModuleTree / buildDirectoryTree / directoryPaths / directoryNodeMatches 纯函数单测
 * （t-1242 目录层级）：平铺 parentId → 树；兄弟顺序保持入参顺序；孤儿按顶级；历史脏数据成环
 * 不死循环；目录下拉数据与左侧树同一层级，路径用 ` / ` 连接（同级可重名，靠路径区分）。
 */
import { describe, expect, it } from 'vitest';
import {
  ALL_MODULES_KEY,
  buildDirectoryTree,
  buildModuleTree,
  directoryNodeMatches,
  directoryPaths,
} from './shared';
import type { DirectorySelectNode, ModuleTreeNode } from './shared';

interface ShapeNode {
  id: string;
  children: ShapeNode[];
}

const shapeOf = (nodes: ModuleTreeNode[]): ShapeNode[] =>
  nodes.map((n) => ({ id: n.moduleId, children: n.children ? shapeOf(n.children) : [] }));

describe('buildModuleTree', () => {
  it('按 parentId 组树，兄弟顺序保持入参顺序', () => {
    const tree = buildModuleTree([
      { id: 'a', parentId: '' },
      { id: 'b', parentId: '' },
      { id: 'a1', parentId: 'a' },
      { id: 'a2', parentId: 'a' },
      { id: 'a1x', parentId: 'a1' },
    ]);
    expect(shapeOf(tree)).toEqual([
      { id: 'a', children: [
        { id: 'a1', children: [{ id: 'a1x', children: [] }] },
        { id: 'a2', children: [] },
      ] },
      { id: 'b', children: [] },
    ]);
    expect(tree[0].key).toBe('mod:a');
  });

  it('父行不存在的孤儿按顶级挂载；parentId 指向自身也按顶级（防自环）', () => {
    const tree = buildModuleTree([
      { id: 'ghost-child', parentId: 'uim-gone' },
      { id: 'self', parentId: 'self' },
      { id: 'ok', parentId: '' },
    ]);
    expect(tree.map((n) => n.moduleId).sort()).toEqual(['ghost-child', 'ok', 'self']);
  });

  it('历史脏数据成环时截断环边、模块不丢失、不死循环', () => {
    const tree = buildModuleTree([
      { id: 'x', parentId: 'y' },
      { id: 'y', parentId: 'x' },
    ]);
    // 互相成环的两行都无法到达顶级：环内首行兜底挂为顶级，环边被祖先链保护截断。
    expect(shapeOf(tree)).toEqual([{ id: 'x', children: [{ id: 'y', children: [] }] }]);
  });

  it('空模块清单返回空树；ALL_MODULES_KEY 与模块 key 不冲突', () => {
    expect(buildModuleTree([])).toEqual([]);
    expect(ALL_MODULES_KEY.startsWith('mod:')).toBe(false);
  });
});

/** 目录下拉数据的形状：value / path / 子节点（children 缺省 = 叶子）。 */
interface SelectShape {
  value: string;
  path: string;
  children: SelectShape[];
}

const selectShapeOf = (nodes: DirectorySelectNode[]): SelectShape[] =>
  nodes.map((n) => ({ value: n.value, path: n.path, children: n.children ? selectShapeOf(n.children) : [] }));

describe('buildDirectoryTree', () => {
  it('与左侧目录树同一层级：value = 目录 id，path 是 ` / ` 连接的完整路径', () => {
    const tree = buildDirectoryTree([
      { id: 'a', name: '登录' },
      { id: 'b', name: '订单' },
      { id: 'a1', name: '表单', parentId: 'a' },
      { id: 'a1x', name: '下拉', parentId: 'a1' },
    ]);
    expect(selectShapeOf(tree)).toEqual([
      { value: 'a', path: '登录', children: [
        { value: 'a1', path: '登录 / 表单', children: [{ value: 'a1x', path: '登录 / 表单 / 下拉', children: [] }] },
      ] },
      { value: 'b', path: '订单', children: [] },
    ]);
  });

  it('不同上级下的同名目录靠路径区分（名称只在同级唯一）；叶子节点不带 children 键', () => {
    const tree = buildDirectoryTree([
      { id: 'v10', name: 'V1.0 需求' },
      { id: 'v11', name: 'V1.1 需求' },
      { id: 'login-a', name: '登录', parentId: 'v10' },
      { id: 'login-b', name: '登录', parentId: 'v11' },
    ]);
    const leaves = tree.flatMap((node) => node.children ?? []);
    expect(leaves.map((leaf) => leaf.path)).toEqual(['V1.0 需求 / 登录', 'V1.1 需求 / 登录']);
    // 叶子节点不带 children 键（antd TreeSelect 据此判断能否展开）。
    expect(leaves.some((leaf) => 'children' in leaf)).toBe(false);
  });

  it('孤儿 / 成环按 buildModuleTree 同口径兜底；目录名缺失以 id 兜底展示；空清单返回空数组', () => {
    expect(buildDirectoryTree([])).toEqual([]);
    const tree = buildDirectoryTree([
      { id: 'x', name: 'X', parentId: 'ghost' },
      { id: 'y', name: 'Y', parentId: 'x' },
      { id: 'x', name: 'X', parentId: 'y' },
    ]);
    expect(selectShapeOf(tree)).toEqual([{ value: 'x', path: 'X', children: [{ value: 'y', path: 'X / Y', children: [] }] }]);
    expect(buildDirectoryTree([{ id: 'm1' }])).toEqual([{ value: 'm1', title: 'm1', path: 'm1' }]);
  });
});

describe('directoryPaths', () => {
  it('目录 id → 完整路径（先序），不在目录树里的 id 不出现', () => {
    const paths = directoryPaths([
      { id: 'a', name: '登录' },
      { id: 'a1', name: '表单', parentId: 'a' },
    ]);
    expect([...paths]).toEqual([
      ['a', '登录'],
      ['a1', '登录 / 表单'],
    ]);
    expect(paths.has('gone')).toBe(false);
  });
});

describe('directoryNodeMatches', () => {
  /** 夹具取子节点：层级对不上时直接抛错，不让断言在 undefined 上静默通过。 */
  const childOf = (node: DirectorySelectNode): DirectorySelectNode => {
    const child = node.children?.[0];
    if (!child) throw new Error('fixture: child directory missing');
    return child;
  };
  // 登录 → 表单 → 下拉；订单是另一棵。
  const tree = buildDirectoryTree([
    { id: 'a', name: '登录' },
    { id: 'a1', name: '表单', parentId: 'a' },
    { id: 'a1x', name: '下拉', parentId: 'a1' },
    { id: 'b', name: '订单' },
  ]);
  const [login, orders] = tree;
  const form = childOf(login);

  it('空查询全部保留；自身路径命中保留', () => {
    expect(tree.every((node) => directoryNodeMatches(node, '  '))).toBe(true);
    expect(directoryNodeMatches(form, '表单')).toBe(true);
    expect(directoryNodeMatches(orders, '表单')).toBe(false);
  });

  it('子孙命中时祖先行保留（缩进不丢上下文）；按完整路径匹配，同级同名目录可区分', () => {
    expect(directoryNodeMatches(login, '下拉')).toBe(true);
    expect(directoryNodeMatches(form, '下拉')).toBe(true);
    expect(directoryNodeMatches(orders, '下拉')).toBe(false);
    const same = buildDirectoryTree([
      { id: 'v10', name: 'V1.0' },
      { id: 'v11', name: 'V1.1' },
      { id: 'login-a', name: '登录', parentId: 'v10' },
      { id: 'login-b', name: '登录', parentId: 'v11' },
    ]);
    const [v10, v11] = same;
    expect(directoryNodeMatches(childOf(v10), 'v1.0 / 登')).toBe(true);
    expect(directoryNodeMatches(childOf(v11), 'v1.0 / 登')).toBe(false);
  });
});
