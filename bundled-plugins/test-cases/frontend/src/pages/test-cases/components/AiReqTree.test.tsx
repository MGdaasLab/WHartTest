import React from 'react';
import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { ConfigProvider } from 'antd';
import { AiReqTree } from './AiReqTree';
import { buildRequirementTree } from '../utils/tree';
import { getCopy } from '../../../i18n';
import type { RequirementDocCatalog, TreeReqIndexNode } from '../../../types';

const t = getCopy('zh');

function makeTree(
  requirements: TreeReqIndexNode[],
  documents: RequirementDocCatalog[] = [],
) {
  return buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule, documents);
}

const baseReqs: TreeReqIndexNode[] = [
  {
    id: 'r1', code: 'REQ-001', title: '登录成功', count: 2, change: '',
    documentId: 'd1', documentName: '用户文档', moduleId: 'm1', moduleName: '认证模块',
  },
  {
    id: 'r2', code: 'REQ-002', title: '找回密码', count: 0, change: '',
    documentId: 'd1', documentName: '用户文档', moduleId: 'm1', moduleName: '认证模块',
  },
];

// 树默认收起（WHTEST-2383）：按文档 / 模块行找切换箭头，展开后下一层行才可见。
const switcherOf = (label: string): HTMLElement => {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  const sw = node.querySelector('.ant-tree-switcher') as HTMLElement;
  expect(sw, `${label} 行应有展开箭头`).toBeTruthy();
  return sw;
};

const expandRow = (label: string): void => {
  fireEvent.click(switcherOf(label));
};

describe('AiReqTree', () => {
  it('renders document → module → requirement rows with the linked-case count badge', () => {
    const onToggle = vi.fn();
    render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(baseReqs)} pickedIds={new Set()} onToggle={onToggle} t={t} />
      </ConfigProvider>,
    );
    expect(screen.getByText('用户文档')).toBeTruthy();
    // 默认收起（WHTEST-2383）：逐层展开后下一层行才可见。
    expect(screen.queryByText('认证模块')).toBeNull();
    expandRow('用户文档');
    expect(screen.getByText('认证模块')).toBeTruthy();
    expandRow('认证模块');
    // Requirement rows show the name only — no code prefix.
    expect(screen.getByText('登录成功')).toBeTruthy();
    expect(screen.queryByText(/REQ-001/)).toBeNull();
    // The row stretches so the badge can pin to the far right edge.
    expect(screen.getByText('登录成功').closest('.tc-req-title--picker')).toBeTruthy();
    // Only requirements with linked cases carry the count badge.
    expect(screen.getByText('2 条', { selector: '.tc-req-count' })).toBeTruthy();
    expect(screen.queryByText('0 条', { selector: '.tc-req-count' })).toBeNull();
  });

  it('shows the per-row version tag only where the label function returns one (版本范围挑选口径)', () => {
    const onToggle = vi.fn();
    const versionLabel = (reqId: string): string => (reqId === 'r1' ? 'V1.0' : '');
    render(
      <ConfigProvider>
        <AiReqTree
          tree={makeTree(baseReqs)}
          pickedIds={new Set()}
          onToggle={onToggle}
          t={t}
          versionLabel={versionLabel}
        />
      </ConfigProvider>,
    );
    expandRow('用户文档');
    expandRow('认证模块');
    // 命中的行带版本标签（quiet 样式、缩略说明），未命中的行不带。
    expect(screen.getByText('V1.0', { selector: '.tc-req-version' })).toBeTruthy();
    expect(screen.queryByText('V1.0', { selector: '.tc-req-count' })).toBeNull();
    const rowOf = (label: string): HTMLElement | null =>
      screen.getByText(label).closest('.tc-req-title--picker');
    expect(rowOf('登录成功')?.querySelector('.tc-req-version')).toBeTruthy();
    expect(rowOf('找回密码')?.querySelector('.tc-req-version')).toBeNull();
  });

  it('checking a document toggles all of its requirement leaves', () => {
    const onToggle = vi.fn();
    const { container } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(baseReqs)} pickedIds={new Set()} onToggle={onToggle} t={t} />
      </ConfigProvider>,
    );
    // 先展开文档与模块（默认收起）：四行 checkbox 才都渲染。
    fireEvent.click(switcherOf('用户文档'));
    fireEvent.click(switcherOf('认证模块'));
    // Checkboxes render top-down: document, module, then the two requirement leaves.
    const checkboxes = container.querySelectorAll('.ant-tree-checkbox');
    expect(checkboxes.length).toBe(4);
    fireEvent.click(checkboxes[0]);
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(onToggle).toHaveBeenCalledWith(['r1', 'r2'], true);
  });

  it('checking a module toggles only its own requirements', () => {
    const onToggle = vi.fn();
    const reqs: TreeReqIndexNode[] = [
      ...baseReqs,
      {
        id: 'r3', code: 'REQ-003', title: '另一模块需求', count: 0, change: '',
        documentId: 'd1', documentName: '用户文档', moduleId: 'm2', moduleName: '资料模块',
      },
    ];
    const { container } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(reqs)} pickedIds={new Set()} onToggle={onToggle} t={t} />
      </ConfigProvider>,
    );
    // 先展开文档与两个模块（默认收起）：全部 checkbox 才渲染。
    fireEvent.click(switcherOf('用户文档'));
    fireEvent.click(switcherOf('认证模块'));
    fireEvent.click(switcherOf('资料模块'));
    const checkboxes = container.querySelectorAll('.ant-tree-checkbox');
    expect(checkboxes.length).toBe(6); // doc + 2 modules + 3 requirements
    fireEvent.click(checkboxes[1]); // 认证模块
    // The check event syncs every visible leaf: r1/r2 turn on with the module, r3 stays off.
    expect(onToggle).toHaveBeenCalledTimes(2);
    expect(onToggle).toHaveBeenNthCalledWith(1, ['r1', 'r2'], true);
    expect(onToggle).toHaveBeenNthCalledWith(2, ['r3'], false);
  });

  it('clicking a requirement title toggles only that requirement', () => {
    const onToggle = vi.fn();
    const picked = new Set(['r1']);
    render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(baseReqs)} pickedIds={picked} onToggle={onToggle} t={t} />
      </ConfigProvider>,
    );
    // 默认收起：先展开文档与模块。
    fireEvent.click(switcherOf('用户文档'));
    fireEvent.click(switcherOf('认证模块'));
    fireEvent.click(screen.getByText('登录成功'));
    expect(onToggle).toHaveBeenCalledWith(['r1'], false);
    fireEvent.click(screen.getByText('找回密码'));
    expect(onToggle).toHaveBeenLastCalledWith(['r2'], true);
  });

  it('hides deleted requirements; a module left without live ones disappears too', () => {
    const onToggle = vi.fn();
    const reqs: TreeReqIndexNode[] = [
      {
        id: 'r9', code: 'REQ-009', title: '已删除需求', count: 1, change: 'deleted',
        documentId: 'd1', documentName: '用户文档', moduleId: 'm1', moduleName: '认证模块',
      },
      {
        id: 'r1', code: 'REQ-001', title: '登录成功', count: 0, change: '',
        documentId: 'd1', documentName: '用户文档', moduleId: 'm2', moduleName: '资料模块',
      },
    ];
    const { container } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(reqs)} pickedIds={new Set()} onToggle={onToggle} t={t} />
      </ConfigProvider>,
    );
    // 默认收起：先展开文档与幸存模块。
    fireEvent.click(switcherOf('用户文档'));
    fireEvent.click(switcherOf('资料模块'));
    // The deleted requirement and its now-empty module are both gone from the picker.
    expect(screen.queryByText('已删除需求')).toBeNull();
    expect(screen.queryByText('认证模块')).toBeNull();
    expect(screen.getByText('资料模块')).toBeTruthy();
    expect(screen.getByText('登录成功')).toBeTruthy();
    // Checking the surviving module toggles only its own live requirement.
    const checkboxes = container.querySelectorAll('.ant-tree-checkbox');
    expect(checkboxes.length).toBe(3); // doc + 1 module + 1 requirement
    fireEvent.click(checkboxes[1]);
    expect(onToggle).toHaveBeenCalledWith(['r1'], true);
  });

  it('marks new and changed requirement points with the spec-style revision tags', () => {
    const reqs: TreeReqIndexNode[] = [
      { ...baseReqs[0], changeTag: 'new' },
      { ...baseReqs[1], changeTag: 'modified' },
    ];
    const { container } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(reqs)} pickedIds={new Set()} onToggle={vi.fn()} t={t} />
      </ConfigProvider>,
    );
    // 默认收起：展开后需求行的标签才渲染。
    fireEvent.click(switcherOf('用户文档'));
    fireEvent.click(switcherOf('认证模块'));
    expect(screen.getByText('新增', { selector: '.tc-req-change-tag--accent' })).toBeTruthy();
    expect(screen.getByText('修改', { selector: '.tc-req-change-tag--warning' })).toBeTruthy();
    // Un-tagged rows stay bare: the tag count matches the tagged requirements only.
    expect(container.querySelectorAll('.tc-req-change-tag')).toHaveLength(2);
  });

  it('expands a document when its title is clicked and collapses on the second click; empty copy without nodes', () => {
    const { container } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree(baseReqs)} pickedIds={new Set()} onToggle={vi.fn()} t={t} />
      </ConfigProvider>,
    );
    // 默认收起（WHTEST-2383）：第一次点文档标题展开，第二次收起；受控展开只翻开关状态，
    // 文档行始终渲染（标题留在 DOM 里）。
    fireEvent.click(screen.getByText('用户文档'));
    expect(screen.getByText('认证模块')).toBeTruthy();
    fireEvent.click(screen.getByText('用户文档'));
    expect(screen.queryByText('认证模块')).toBeNull();
    expect(screen.getByText('用户文档')).toBeTruthy();
    expect(container.querySelector('.ant-tree')).toBeTruthy();

    const { container: emptyContainer } = render(
      <ConfigProvider>
        <AiReqTree tree={makeTree([])} pickedIds={new Set()} onToggle={vi.fn()} t={t} />
      </ConfigProvider>,
    );
    expect(emptyContainer.textContent).toContain(t.reqPickerEmpty);
  });
});
