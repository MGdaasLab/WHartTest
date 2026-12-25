import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { buildRequirementTree } from '../utils/tree';
import { CaseTree } from './CaseTree';
import { getCopy } from '../../../i18n';
import type { ModuleFilter, ModuleIndex, TreeReqIndexNode } from '../../../types';

const requirements: TreeReqIndexNode[] = [
  { id: 'r1', code: 'REQ-1', title: 'Login succeeds', documentId: 'doc-1', documentName: 'Login doc', moduleId: 'mod-1', moduleName: 'Login module', count: 2, change: '' },
  { id: 'r2', code: 'REQ-2', title: 'Logout', documentId: 'doc-1', documentName: 'Login doc', moduleId: 'mod-1', moduleName: 'Login module', count: 0, change: 'changed', changeReason: '文档更新至 v2' },
];

function toggleSwitcher(label: string) {
  const switcher = screen
    .getByText(label)
    .closest('.ant-tree-treenode')
    ?.querySelector('.ant-tree-switcher');
  expect(switcher).toBeTruthy();
  fireEvent.click(switcher as HTMLElement);
}

describe('CaseTree', () => {
  it('starts fully collapsed and lets the user expand down to requirements', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );
    // Only the top-level document row is visible; modules and requirements stay closed.
    expect(screen.getByText('Login doc')).toBeTruthy();
    expect(screen.queryByText('Login module')).toBeNull();
    expect(screen.queryByText('Login succeeds')).toBeNull();

    toggleSwitcher('Login doc');
    expect(screen.getByText('Login module')).toBeTruthy();
    expect(screen.queryByText('Login succeeds')).toBeNull();
    toggleSwitcher('Login module');
    expect(screen.getByText('Login succeeds')).toBeTruthy();
    expect(screen.getByText('Logout')).toBeTruthy();
  });

  it('filters by a requirement, a module group, and clears from the root', () => {
    const onRequirementSelect = vi.fn();
    const onGroupSelect = vi.fn();
    const onClearSelect = vi.fn();
    const t = getCopy('zh');
    const tree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);

    const { container } = render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={onRequirementSelect}
        onGroupSelect={onGroupSelect}
        onClearSelect={onClearSelect}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );
    toggleSwitcher('Login doc');
    toggleSwitcher('Login module');

    // Requirement rows show titles only (no code / trailing count).
    fireEvent.click(screen.getByText('Login succeeds'));
    expect(onRequirementSelect).toHaveBeenCalledWith('r1');
    expect(screen.queryByText(/REQ-1/)).toBeNull();
    expect(screen.queryByText(/\(2\)/)).toBeNull();
    // A modified requirement carries the Requirements-plugin style revision tag (修改), not an
    // exclamation icon.
    expect(container.querySelectorAll('.tc-req-change-tag')).toHaveLength(1);
    expect(screen.getByText('修改')).toBeTruthy();

    fireEvent.click(screen.getByText('Login module'));
    expect(onGroupSelect).toHaveBeenCalledWith(['r1', 'r2']);
    // Clicking a parent title also collapses it; clicking again re-expands and re-selects.
    expect(screen.queryByText('Logout')).toBeNull();
    fireEvent.click(screen.getByText('Login module'));
    expect(screen.getByText('Logout')).toBeTruthy();

    fireEvent.click(screen.getByText(t.allCases));
    expect(onClearSelect).toHaveBeenCalled();
    expect(screen.getByText('Logout')).toBeTruthy();
  });

  it('toggles expand/collapse from the title while the switcher keeps working on its own', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );

    // Parents start collapsed; clicking the document title expands the branch.
    fireEvent.click(screen.getByText('Login doc'));
    expect(screen.getByText('Login module')).toBeTruthy();
    // Clicking it again collapses it.
    fireEvent.click(screen.getByText('Login doc'));
    expect(screen.queryByText('Login module')).toBeNull();

    // The switcher arrow still toggles independently of the title.
    const switcher = screen
      .getByText('Login doc')
      .closest('.ant-tree-treenode')
      ?.querySelector('.ant-tree-switcher');
    expect(switcher).toBeTruthy();
    fireEvent.click(switcher as HTMLElement);
    expect(screen.getByText('Login module')).toBeTruthy();
    fireEvent.click(switcher as HTMLElement);
    expect(screen.queryByText('Login module')).toBeNull();
    fireEvent.click(screen.getByText('Login doc'));
    expect(screen.getByText('Login module')).toBeTruthy();
    toggleSwitcher('Login module');

    // Leaf titles only select: the requirement's siblings stay visible.
    fireEvent.click(screen.getByText('Login succeeds'));
    expect(screen.getByText('Logout')).toBeTruthy();
  });

  it('selects a catalog module with no linked cases instead of ignoring the click', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree([], 'zh', t.noDocument, t.noModule, [
      {
        documentId: 'doc-empty',
        documentName: 'Empty PRD',
        modules: [{ moduleId: 'mod-empty', moduleName: 'No cases yet' }],
      },
    ]);
    const onGroupSelect = vi.fn();
    const onClearSelect = vi.fn();
    const onPlaceholderSelect = vi.fn();
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={onGroupSelect}
        onClearSelect={onClearSelect}
        placeholderKey={null}
        onPlaceholderSelect={onPlaceholderSelect}
        t={t}
      />,
    );
    expect(screen.getByText('Empty PRD')).toBeTruthy();
    toggleSwitcher('Empty PRD');
    fireEvent.click(screen.getByText('No cases yet'));
    // The placeholder node reports itself (the list shows a dedicated empty state) instead of
    // swallowing the click; it must not clear the filter either.
    expect(onPlaceholderSelect).toHaveBeenCalledWith({ key: 'mod:doc-empty:mod-empty', label: 'No cases yet' });
    expect(onGroupSelect).not.toHaveBeenCalled();
    expect(onClearSelect).not.toHaveBeenCalled();
  });

  it('keeps the placeholder node selected via placeholderKey and resets when it disappears', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree([], 'zh', t.noDocument, t.noModule, [
      {
        documentId: 'doc-empty',
        documentName: 'Empty PRD',
        modules: [{ moduleId: 'mod-empty', moduleName: 'No cases yet' }],
      },
    ]);
    const props = {
      tree,
      activeRequirementIds: [] as string[],
      onRequirementSelect: vi.fn(),
      onGroupSelect: vi.fn(),
      onClearSelect: vi.fn(),
      onPlaceholderSelect: vi.fn(),
      t,
    };
    const { container, rerender } = render(<CaseTree {...props} placeholderKey={null} />);
    toggleSwitcher('Empty PRD');
    rerender(<CaseTree {...props} placeholderKey="mod:doc-empty:mod-empty" />);
    expect(
      container.querySelector('.ant-tree-treenode-selected')?.textContent,
    ).toContain('No cases yet');

    // The placeholder node disappeared from the tree (catalog refresh): highlight falls back.
    rerender(
      <CaseTree {...props} placeholderKey="mod:doc-empty:mod-empty" tree={[]} />,
    );
    expect(container.querySelectorAll('.ant-tree-treenode-selected').length).toBe(0);
  });

  it('keeps the filter when clicking a child of the active group or the selected node again', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    const onRequirementSelect = vi.fn();
    const onGroupSelect = vi.fn();
    const onClearSelect = vi.fn();
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={['r1', 'r2']}
        onRequirementSelect={onRequirementSelect}
        onGroupSelect={onGroupSelect}
        onClearSelect={onClearSelect}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );

    // With the module group active, clicking one of its children must select that requirement
    // (antd Tree's deselect result from an over-broad selectedKeys used to clear the filter).
    toggleSwitcher('Login doc');
    toggleSwitcher('Login module');
    fireEvent.click(screen.getByText('Login succeeds'));
    expect(onRequirementSelect).toHaveBeenCalledWith('r1');
    expect(onClearSelect).not.toHaveBeenCalled();

    // Clicking the already active group again keeps the group filter instead of clearing it.
    fireEvent.click(screen.getByText('Login module'));
    fireEvent.click(screen.getByText('Login module'));
    expect(onGroupSelect).toHaveBeenCalledWith(['r1', 'r2']);
    expect(onGroupSelect).toHaveBeenCalledTimes(2);
    expect(onClearSelect).not.toHaveBeenCalled();
  });

  it('filters tree data with the built-in search and restores rows when cleared', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );

    // The sidebar reference defines an icon-led “all cases” row.
    const allTitle = screen.getByText(t.allCases).closest('.tc-tree-all-title');
    expect(allTitle?.querySelector('svg')).toBeTruthy();

    fireEvent.change(screen.getByPlaceholderText(t.treeSearchPlaceholder), {
      target: { value: 'logout' },
    });
    // A matched leaf keeps its ancestors visible, while unrelated siblings are filtered out.
    expect(screen.getByText('Logout')).toBeTruthy();
    expect(screen.getByText('Login doc')).toBeTruthy();
    expect(screen.getByText('Login module')).toBeTruthy();
    expect(screen.queryByText('Login succeeds')).toBeNull();

    fireEvent.change(screen.getByPlaceholderText(t.treeSearchPlaceholder), {
      target: { value: '' },
    });
    // Default-collapsed state resumes after clearing the search.
    expect(screen.getByText('Login doc')).toBeTruthy();
    expect(screen.queryByText('Login module')).toBeNull();
    expect(screen.queryByText('Login succeeds')).toBeNull();
  });

  it('shows an empty state when no requirements are supplied', () => {
    const t = getCopy('zh');
    render(
      <CaseTree
        tree={[]}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );
    expect(screen.getByText(t.treeEmpty)).toBeTruthy();
  });

  it('shows 新增 / 修改 revision tags from the requirements plugin and hides deleted revision points', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(
      [
        { ...requirements[0], changeTag: 'new' },
        { ...requirements[1], change: '', changeTag: 'modified', changeReason: '' },
        { ...requirements[0], id: 'r3', code: 'REQ-3', title: 'Removed revision', changeTag: 'deleted' },
      ],
      'zh', t.noDocument, t.noModule,
    );
    const { container } = render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );
    toggleSwitcher('Login doc');
    toggleSwitcher('Login module');
    expect(container.querySelector('.tc-req-change-tag--accent')?.textContent).toBe('新增');
    expect(container.querySelector('.tc-req-change-tag--warning')?.textContent).toBe('修改');
    expect(screen.queryByText('Removed revision')).toBeNull();
  });

  it('never renders a deleted requirement point (filtered by the shared builder)', () => {
    const t = getCopy('zh');
    const tree = buildRequirementTree(
      [
        ...requirements,
        { id: 'r9', code: 'REQ-9', title: 'Ghost requirement', documentId: 'doc-1', documentName: 'Login doc', moduleId: 'mod-1', moduleName: 'Login module', count: 1, change: 'deleted', changeReason: '需求已删除' },
      ],
      'zh', t.noDocument, t.noModule,
    );
    render(
      <CaseTree
        tree={tree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
      />,
    );
    toggleSwitcher('Login doc');
    toggleSwitcher('Login module');
    expect(screen.queryByText('Ghost requirement')).toBeNull();
    // The live rows and their group are untouched.
    expect(screen.getByText('Login succeeds')).toBeTruthy();
    expect(screen.getByText('Logout')).toBeTruthy();
  });

  it('adds the 未关联需求 level with editable module rows and a + on the group row', () => {
    const t = getCopy('zh');
    expect(t.unlinkedRequirements).toBe('未关联需求');
    const reqTree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    const moduleTree: ModuleIndex = {
      modules: [
        { name: '项目 / 子', count: 2 },
        { name: '其他', count: 1 },
      ],
      unclassified: 1,
    };
    const onModuleSelect = vi.fn();
    const onModuleCreate = vi.fn();
    const onModuleRename = vi.fn();
    const onModuleDelete = vi.fn();
    const onClearSelect = vi.fn();
    const props = {
      tree: reqTree,
      activeRequirementIds: [],
      onRequirementSelect: vi.fn(),
      onGroupSelect: vi.fn(),
      onClearSelect,
      onPlaceholderSelect: vi.fn(),
      t,
      moduleTree,
      activeModuleFilter: null as ModuleFilter | null,
      onModuleSelect,
      onModuleCreate,
      onModuleRename,
      onModuleDelete,
      canWrite: true,
      lang: 'zh' as const,
    };
    const { container, rerender } = render(<CaseTree {...props} />);

    // Everything starts collapsed: top-level requirement doc + the 未关联需求 group only.
    expect(screen.getByText('Login doc')).toBeTruthy();
    expect(screen.getByText(t.unlinkedRequirements)).toBeTruthy();
    expect(screen.queryByText('Login module')).toBeNull();
    expect(screen.queryByText('Login succeeds')).toBeNull();
    expect(screen.queryByText('项目')).toBeNull();
    expect(screen.queryByText(t.unclassified)).toBeNull();

    toggleSwitcher('Login doc');
    toggleSwitcher('Login module');
    expect(screen.getByText('Login succeeds')).toBeTruthy();
    expect(screen.getByText('修改')).toBeTruthy();
    // Only requirement rows carry revision tags.
    expect(container.querySelectorAll('.tc-req-change-tag')).toHaveLength(1);

    // The + lives on the 未关联需求 group action column even while collapsed; once the
    // group is expanded, module rows below keep the ⋯ menu.
    fireEvent.click(screen.getByRole('button', { name: t.newModule }));
    expect(onModuleCreate).toHaveBeenCalledWith('');
    expect(container.querySelectorAll('.tc-tree-actions button')).toHaveLength(1);
    fireEvent.click(screen.getByText(t.unlinkedRequirements));
    expect(screen.getByText('项目')).toBeTruthy();
    expect(screen.getByText('其他')).toBeTruthy();
    expect(screen.getByText(t.unclassified)).toBeTruthy();
    // Nested module directories start collapsed too (project + other + group plus = 3 buttons).
    expect(screen.queryByText('子')).toBeNull();
    expect(container.querySelectorAll('.tc-tree-actions button')).toHaveLength(3);

    // Clicking a module dir selects it and expands it on first click.
    fireEvent.click(screen.getByText('项目'));
    expect(onModuleSelect).toHaveBeenCalledWith({ kind: 'subtree', path: '项目' });
    expect(screen.getByText('子')).toBeTruthy();
    expect(container.querySelectorAll('.tc-tree-actions button')).toHaveLength(4);
    fireEvent.click(screen.getByText('项目'));
    expect(screen.queryByText('子')).toBeNull();

    fireEvent.click(screen.getByText(t.unclassified));
    expect(onModuleSelect).toHaveBeenLastCalledWith({ kind: 'unclassified' });

    // The group header only toggles the subtree; it does not change the active filter.
    fireEvent.click(screen.getByText(t.unlinkedRequirements));
    expect(screen.queryByText('其他')).toBeNull();
    expect(screen.queryByText(t.unclassified)).toBeNull();
    expect(onModuleSelect).toHaveBeenCalledTimes(3);
    fireEvent.click(screen.getByText(t.unlinkedRequirements));
    expect(screen.getByText('其他')).toBeTruthy();

    fireEvent.click(screen.getByText(t.allCases));
    expect(onClearSelect).toHaveBeenCalled();

    rerender(<CaseTree {...props} activeModuleFilter={{ kind: 'subtree', path: '项目' }} />);
    expect(container.querySelector('.ant-tree-treenode-selected')?.textContent).toContain('项目');
    rerender(<CaseTree {...props} activeModuleFilter={{ kind: 'unclassified' }} />);
    expect(container.querySelector('.ant-tree-treenode-selected')?.textContent).toContain(
      t.unclassified,
    );
  });

  it('hides all module actions when the user cannot write', () => {
    const t = getCopy('zh');
    const reqTree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule);
    const { container } = render(
      <CaseTree
        tree={reqTree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={vi.fn()}
        t={t}
        moduleTree={{ modules: [{ name: '项目', count: 1 }], unclassified: 0 }}
        activeModuleFilter={null}
        onModuleSelect={vi.fn()}
        onModuleCreate={vi.fn()}
        onModuleRename={vi.fn()}
        onModuleDelete={vi.fn()}
        canWrite={false}
      />,
    );
    expect(screen.getByText(t.unlinkedRequirements)).toBeTruthy();
    expect(container.querySelectorAll('.tc-tree-actions')).toHaveLength(0);
  });

  // WHTEST-2254: a case saved with a requirement functional module as its module field must
  // surface under that module node, not as a duplicate directory in the 未关联需求 group.
  it('attaches same-name module directories to the requirement module node and selects it combined', () => {
    const t = getCopy('zh');
    const reqTree = buildRequirementTree(requirements, 'zh', t.noDocument, t.noModule, [
      {
        documentId: 'doc-1',
        documentName: 'Login doc',
        modules: [{ moduleId: 'mod-1', moduleName: 'Login module' }],
      },
    ]);
    const moduleTree: ModuleIndex = {
      modules: [
        { name: 'Login module', count: 2 },
        { name: 'Login module / 子目录', count: 1 },
        { name: '独立目录', count: 3 },
      ],
      unclassified: 0,
    };
    const onRequirementModuleSelect = vi.fn();
    const onModuleSelect = vi.fn();
    const props = {
      tree: reqTree,
      activeRequirementIds: [] as string[],
      activeRequirementModule: '',
      onRequirementSelect: vi.fn(),
      onGroupSelect: vi.fn(),
      onRequirementModuleSelect,
      onClearSelect: vi.fn(),
      onPlaceholderSelect: vi.fn(),
      t,
      moduleTree,
      activeModuleFilter: null as ModuleFilter | null,
      onModuleSelect,
      canWrite: false,
      lang: 'zh' as const,
    };
    const { container, rerender } = render(<CaseTree {...props} />);

    toggleSwitcher('Login doc');
    // The requirement tree module node holds its requirement points plus the same-name directory
    // subtree; the same-name entries must not reappear in the unlinked group.
    toggleSwitcher('Login module');
    expect(screen.getByText('Login succeeds')).toBeTruthy();
    expect(container.querySelector('[title="Login module / 子目录"]')?.textContent).toContain('子目录');
    toggleSwitcher(t.unlinkedRequirements);
    expect(screen.getByText('独立目录')).toBeTruthy();
    // `[title=...]` would also match antd's content-wrapper tooltip on the module node itself,
    // so the unlinked group is asserted through the directory-name spans (tc-tree-name).
    expect(container.querySelector('.tc-tree-name[title="Login module"]')).toBeNull();
    expect(container.querySelector('.tc-tree-name[title="独立目录"]')?.textContent).toContain('独立目录');

    // Clicking the module node fires the combined selection (requirement ids + module name).
    fireEvent.click(screen.getByText('Login module'));
    expect(onRequirementModuleSelect).toHaveBeenCalledWith('Login module', ['r1', 'r2']);
    expect(onModuleSelect).not.toHaveBeenCalled();

    // The active module selection highlights the module node even with ids attached.
    rerender(
      <CaseTree
        {...props}
        activeRequirementIds={['r1', 'r2']}
        activeRequirementModule="Login module"
      />,
    );
    expect(container.querySelector('.ant-tree-treenode-selected')?.textContent).toContain(
      'Login module',
    );
  });

  it('selects a module node with only directory cases combined, without ids', () => {
    const t = getCopy('zh');
    // A catalog module no requirement links: only a same-name directory's cases belong to it.
    const reqTree = buildRequirementTree([], 'zh', t.noDocument, t.noModule, [
      {
        documentId: 'doc-1',
        documentName: 'Login doc',
        modules: [{ moduleId: 'mod-1', moduleName: 'Login module' }],
      },
    ]);
    const onRequirementModuleSelect = vi.fn();
    const onPlaceholderSelect = vi.fn();
    render(
      <CaseTree
        tree={reqTree}
        activeRequirementIds={[]}
        onRequirementSelect={vi.fn()}
        onGroupSelect={vi.fn()}
        onRequirementModuleSelect={onRequirementModuleSelect}
        onClearSelect={vi.fn()}
        onPlaceholderSelect={onPlaceholderSelect}
        t={t}
        moduleTree={{ modules: [{ name: 'Login module', count: 2 }], unclassified: 0 }}
        activeModuleFilter={null}
        onModuleSelect={vi.fn()}
        canWrite={false}
        lang="zh"
      />,
    );
    toggleSwitcher('Login doc');
    fireEvent.click(screen.getByText('Login module'));
    expect(onRequirementModuleSelect).toHaveBeenCalledWith('Login module', []);
    expect(onPlaceholderSelect).not.toHaveBeenCalled();
  });
});
