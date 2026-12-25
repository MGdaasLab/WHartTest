/**
 * CaseTree（用例页左侧目录树）单测：只渲染插件自己的目录（ui_modules），不镜像测试用例侧的
 * 需求树——根节点与顶级目录平级、顶级目录默认可见各自收起 / 目录行筛选与层级展开 / 根节点加号
 * 新建顶级目录 / 三点菜单 / reveal 展开上级 / 选中态派生与回落 / 只读降级 / 树顶搜索 /
 * 展开集合按人持久化与读回。
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { updateScope } from '../../../api';
import { installBridge, removeBridge } from '../../../test/mockBridge';
import { getCopy } from '../../../i18n';
import type { ModuleItem } from '../../../types';
import { CaseTree } from './CaseTree';

const t = getCopy('zh');

/** 目录实体（后端按 sort 升序的平铺行）：顶级 + 子级 + 空顶级 + 另两棵两级目录。 */
const modules: ModuleItem[] = [
  { id: 'uim-1', name: '冒烟模块', parentId: '', caseCount: 3 },
  { id: 'uim-2', name: '回归子模块', parentId: 'uim-1', caseCount: 1 },
  { id: 'uim-3', name: '独立模块', parentId: '', caseCount: 0 },
  { id: 'uim-4', name: 'V1.0 需求', parentId: '', caseCount: 2 },
  { id: 'uim-5', name: '登录', parentId: 'uim-4', caseCount: 2 },
  { id: 'uim-6', name: 'V1.1 需求', parentId: '', caseCount: 1 },
  { id: 'uim-7', name: '登录', parentId: 'uim-6', caseCount: 1 },
];

type CaseTreeProps = Parameters<typeof CaseTree>[0];

const baseProps = (overrides: Partial<CaseTreeProps> = {}): CaseTreeProps => ({
  canWrite: true,
  modules,
  activeModuleId: '',
  copy: t,
  onClearSelect: vi.fn(),
  onModuleCreate: vi.fn(),
  onModuleSelect: vi.fn(),
  onModuleRename: vi.fn(),
  onModuleDelete: vi.fn(),
  ...overrides,
});

const switcherOf = (label: string): HTMLElement => {
  const sw = screen
    .getByText(label)
    .closest('.ant-tree-treenode')
    ?.querySelector('.ant-tree-switcher');
  expect(sw).toBeTruthy();
  return sw as HTMLElement;
};

const rowOf = (label: string): HTMLElement =>
  screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;

/** 展开集合经 prefs 缓存在模块级内存里，会跨用例泄漏：每条用例用独立的项目 id 隔离开。 */
let scopeSeq = 0;

/** 最近一次 plugin.store.put 存下的展开集合（没有写过返回 undefined）。 */
const lastSavedExpanded = (fixture: { rpc: { mock: { calls: unknown[][] } } }) => {
  const putCall = [...fixture.rpc.mock.calls].reverse().find((c) => c[0] === 'plugin.store.put');
  return (putCall?.[1] as { value?: { caseTreeExpanded?: string[] } } | undefined)?.value?.caseTreeExpanded;
};

describe('CaseTree', () => {
  beforeEach(() => {
    removeBridge();
    scopeSeq += 1;
    updateScope({ lang: 'zh', projectId: `p-case-tree-${scopeSeq}`, versionId: 'pv-1', scope: 'current', canWrite: true, readOnlyReasonKey: '' });
  });
  afterEach(() => {
    removeBridge();
  });

  it('只渲染自己的目录树：根节点与顶级目录平级、二级目录默认收起，没有需求文档 / 需求点 / 收纳组', () => {
    render(<CaseTree {...baseProps()} />);
    // 根节点是叶子（没有展开箭头），与目录行平级：首屏就能看到全部顶级目录。
    const rootRow = rowOf(t.allCases);
    expect(rootRow.querySelector('.ant-tree-switcher-noop')).toBeTruthy();
    expect(screen.getByText('冒烟模块')).toBeTruthy();
    expect(screen.getByText('独立模块')).toBeTruthy();
    // 二级目录仍收起。
    expect(screen.queryByText('回归子模块')).toBeNull();
    // 不镜像测试用例侧的需求树。
    expect(screen.queryByText(/未关联需求/)).toBeNull();
    expect(screen.queryByText(/需求点/)).toBeNull();
  });

  it('不同上级下的同名目录并存：各自是独立的行', () => {
    render(<CaseTree {...baseProps()} />);
    fireEvent.click(switcherOf('V1.0 需求'));
    fireEvent.click(switcherOf('V1.1 需求'));
    expect(screen.getAllByText('登录')).toHaveLength(2);
  });

  it('点目录行按 moduleId 筛选：父目录同时展开子目录，点根节点清空筛选', () => {
    const onModuleSelect = vi.fn();
    const onClearSelect = vi.fn();
    render(<CaseTree {...baseProps({ onModuleSelect, onClearSelect })} />);
    // 层级：点父目录行同时筛选并展开子目录。
    fireEvent.click(screen.getByText('冒烟模块'));
    expect(onModuleSelect).toHaveBeenLastCalledWith('uim-1');
    expect(screen.getByText('回归子模块')).toBeTruthy();
    // 点子目录行同样按自身 id 筛选。
    fireEvent.click(screen.getByText('回归子模块'));
    expect(onModuleSelect).toHaveBeenLastCalledWith('uim-2');
    expect(onClearSelect).not.toHaveBeenCalled();
    // 箭头独立开合，不触发筛选回调。
    const calls = onModuleSelect.mock.calls.length;
    fireEvent.click(switcherOf('冒烟模块'));
    expect(screen.queryByText('回归子模块')).toBeNull();
    expect(onModuleSelect.mock.calls.length).toBe(calls);
    // 根节点点击 = 清空目录筛选。
    fireEvent.click(screen.getByText(t.allCases));
    expect(onClearSelect).toHaveBeenCalledTimes(1);
  });

  it('根节点加号新建顶级目录（parentId 空串），不触发树节点选中', () => {
    const onModuleCreate = vi.fn();
    const onClearSelect = vi.fn();
    render(<CaseTree {...baseProps({ onModuleCreate, onClearSelect })} />);
    const plus = within(rowOf(t.allCases)).getByRole('button', { name: t.newModule });
    fireEvent.click(plus);
    expect(onModuleCreate).toHaveBeenCalledWith('');
    expect(onClearSelect).not.toHaveBeenCalled();
  });

  it('目录行竖向三点菜单：新建子模块带父 id、重命名 / 删除交回调且不触发选中', async () => {
    const onModuleCreate = vi.fn();
    const onModuleRename = vi.fn();
    const onModuleDelete = vi.fn();
    const onModuleSelect = vi.fn();
    render(<CaseTree {...baseProps({ onModuleCreate, onModuleRename, onModuleDelete, onModuleSelect })} />);
    const row = rowOf('冒烟模块');
    const more = within(row).getByRole('button', { name: `${t.moreActions}: 冒烟模块` });
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole('menuitem', { name: t.newSubmodule }));
    expect(onModuleCreate).toHaveBeenCalledWith('uim-1');
    expect(onModuleRename).not.toHaveBeenCalled();
    // 重开菜单点重命名。
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole('menuitem', { name: t.renameModule }));
    expect(onModuleRename).toHaveBeenCalledWith(modules[0]);
    // 重开菜单点删除；全程菜单与触发器点击都不触发树选中筛选。
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole('menuitem', { name: t.deleteModule }));
    expect(onModuleDelete).toHaveBeenCalledWith(modules[0]);
    expect(onModuleSelect).not.toHaveBeenCalled();
  });

  it('目录筛选高亮：activeModuleId 命中行选中，目录被删后回落根节点', () => {
    const view = render(<CaseTree {...baseProps({ activeModuleId: 'uim-1' })} />);
    expect(rowOf('冒烟模块').className).toContain('ant-tree-treenode-selected');
    expect(rowOf(t.allCases).className).not.toContain('ant-tree-treenode-selected');
    // 目录行被删（树刷新后从 modules 里消失）：高亮回落根节点。
    view.rerender(<CaseTree {...baseProps({ activeModuleId: 'uim-1', modules: modules.filter((m) => m.id !== 'uim-1') })} />);
    expect(screen.queryByText('冒烟模块')).toBeNull();
    expect(rowOf(t.allCases).className).toContain('ant-tree-treenode-selected');
    // 筛选 id 对应的目录还在但行还没渲染出来（如刷新间隙）同样回落根节点，不残留高亮。
    view.rerender(<CaseTree {...baseProps({ activeModuleId: 'uim-gone' })} />);
    expect(rowOf(t.allCases).className).toContain('ant-tree-treenode-selected');
    // 二级目录同样按 id 高亮（展开后可见）。
    view.rerender(<CaseTree {...baseProps({ activeModuleId: 'uim-2' })} />);
    fireEvent.click(switcherOf('冒烟模块'));
    expect(rowOf('回归子模块').className).toContain('ant-tree-treenode-selected');
  });

  it('只读降级：根节点无加号、目录行无操作按钮，筛选照常可用', () => {
    const onModuleSelect = vi.fn();
    render(<CaseTree {...baseProps({ canWrite: false, onModuleSelect })} />);
    expect(document.querySelectorAll('.ua-cases-mod-acts')).toHaveLength(0);
    fireEvent.click(screen.getByText('独立模块'));
    expect(onModuleSelect).toHaveBeenCalledWith('uim-3');
  });

  it('没有目录时只剩根节点（有写权限仍可新建顶级目录）', () => {
    render(<CaseTree {...baseProps({ modules: [] })} />);
    expect(screen.getByText(t.allCases)).toBeTruthy();
    expect(within(rowOf(t.allCases)).getByRole('button', { name: t.newModule })).toBeTruthy();
    // 只有一棵树节点（antd Tree 另有一个空的度量占位行，不算）。
    expect(document.querySelectorAll('.ant-tree-treenode[id]')).toHaveLength(1);
  });

  it('新建子模块后 reveal 展开上级目录：新目录立刻可见，展开集合记入偏好', async () => {
    const fixture = installBridge({ handlers: {} });
    const view = render(<CaseTree {...baseProps()} />);
    // 上级目录默认收着：子目录不可见。
    expect(screen.queryByText('回归子模块')).toBeNull();
    view.rerender(<CaseTree {...baseProps({ reveal: { key: 'mod:uim-1', nonce: 1 } })} />);
    expect(screen.getByText('回归子模块')).toBeTruthy();
    await waitFor(() => expect(lastSavedExpanded(fixture)).toEqual(['mod:uim-1']));
    // 已经展开的分支再收到同一请求：不重复写偏好。
    const puts = fixture.rpc.mock.calls.filter((c) => c[0] === 'plugin.store.put').length;
    view.rerender(<CaseTree {...baseProps({ reveal: { key: 'mod:uim-1', nonce: 2 } })} />);
    expect(fixture.rpc.mock.calls.filter((c) => c[0] === 'plugin.store.put')).toHaveLength(puts);
  });

  it('树顶搜索框：输入即过滤树节点（命中与父链保留），清空恢复', async () => {
    render(<CaseTree {...baseProps()} />);
    // AppTree 内置搜索框未声明 type=search，ARIA role 是 textbox。
    const search = screen.getByRole('textbox', { name: t.treeSearchPlaceholder });
    // 命中二级目录：它自己与父链保留并展开，无关的顶级目录隐藏。
    fireEvent.change(search, { target: { value: '回归子' } });
    expect(screen.getByText('回归子模块')).toBeTruthy();
    expect(screen.getByText('冒烟模块')).toBeTruthy();
    expect(screen.queryByText('独立模块')).toBeNull();
    // 清空恢复全树（展开状态回到调用方受控口径：二级目录重新收起）。
    fireEvent.change(search, { target: { value: '' } });
    await waitFor(() => expect(screen.getByText('独立模块')).toBeTruthy());
    expect(screen.queryByText('回归子模块')).toBeNull();
  });

  it('展开集合按人持久化：展开 / 收起分支写 plugin.store.put(caseTreeExpanded)', async () => {
    const fixture = installBridge({ handlers: {} });
    render(<CaseTree {...baseProps()} />);
    fireEvent.click(switcherOf('冒烟模块'));
    await waitFor(() => expect(lastSavedExpanded(fixture)).toEqual(['mod:uim-1']));
    // 再展开另一个顶级目录：集合累积。
    fireEvent.click(switcherOf('V1.0 需求'));
    await waitFor(() => expect(lastSavedExpanded(fixture)).toEqual(['mod:uim-1', 'mod:uim-4']));
    // 收起：对应键移出集合。
    fireEvent.click(switcherOf('冒烟模块'));
    await waitFor(() => expect(lastSavedExpanded(fixture)).toEqual(['mod:uim-4']));
  });

  it('挂载读回偏好：caseTreeExpanded 里的分支直接展开', async () => {
    installBridge({
      handlers: {},
      rpcHandlers: {
        'plugin.store.get': () => ({ found: true, value: { caseTreeExpanded: ['mod:uim-1'] } }),
      },
    });
    render(<CaseTree {...baseProps()} />);
    await waitFor(() => expect(screen.getByText('回归子模块')).toBeTruthy());
  });
});
