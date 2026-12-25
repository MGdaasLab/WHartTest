import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { CaseEditor } from './CaseEditor';
import { getCopy } from '../../../i18n';
import type { ReqSnapshot, TestCase } from '../../../types';

const mocks = vi.hoisted(() => ({
  read: vi.fn(),
  write: vi.fn(),
  notifyCaseChange: vi.fn(async () => undefined),
  loadStoredImprove: vi.fn(),
  saveStoredImprove: vi.fn(async () => undefined),
  clearStoredImprove: vi.fn(async () => undefined),
  attachRequirementSources: vi.fn(async (items: unknown[]) => items),
  prepare: vi.fn(),
  aiComplete: vi.fn(),
}));

vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));

vi.mock('../../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api')>();
  return {
    ...actual,
    read: mocks.read,
    write: mocks.write,
    notifyCaseChange: mocks.notifyCaseChange,
    loadStoredImprove: mocks.loadStoredImprove,
    saveStoredImprove: mocks.saveStoredImprove,
    clearStoredImprove: mocks.clearStoredImprove,
    attachRequirementSources: mocks.attachRequirementSources,
    prepare: mocks.prepare,
    aiComplete: mocks.aiComplete,
  };
});

const fullCase: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: '登录成功',
  module: '登录模块',
  priority: 'P1',
  status: 'approved',
  preconditions: '有账号',
  steps: [{ no: 1, action: '打开登录页', expected: '显示登录表单' }],
  remark: '',
  tags: ['smoke', 'login'],
  createdBy: '张三',
  updatedAt: '2026-12-15T10:00:00Z',
  versionId: 'pv-1',
  requirements: [{
    id: 'r1', code: 'REQ-1', title: '登录成功',
    documentId: 'doc-1', documentName: '用户文档',
    moduleId: 'mod-1', moduleName: '登录模块',
  }],
};

describe('CaseEditor', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.write.mockReset();
    mocks.notifyCaseChange.mockClear();
    mocks.loadStoredImprove.mockReset();
    mocks.loadStoredImprove.mockResolvedValue(null);
    mocks.saveStoredImprove.mockClear();
    mocks.clearStoredImprove.mockClear();
    mocks.attachRequirementSources.mockClear();
    mocks.prepare.mockReset();
    mocks.aiComplete.mockReset();
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: fullCase };
      if (action === 'ai/improve-get') return { item: null };
      return {};
    });
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/update') return { ok: true, item: { ...fullCase, ...payload } };
      return { ok: true };
    });
  });

  function renderEditor(
    opts: {
      caseItem?: TestCase | null;
      onSaved?: (item?: TestCase) => void;
      onClose?: () => void;
      modules?: string[];
      moduleDocs?: React.ComponentProps<typeof CaseEditor>['moduleDocs'];
    } = {},
  ) {
    return render(
      <ConfigProvider>
        <AntdApp>
          <CaseEditor
            open
            caseItem={opts.caseItem ?? null}
            modules={opts.modules ?? ['登录模块', '订单模块']}
            moduleDocs={opts.moduleDocs}
            lang="zh"
            t={getCopy('zh')}
            canWrite
            onClose={opts.onClose ?? vi.fn()}
            onSaved={opts.onSaved ?? vi.fn()}
          />
        </AntdApp>
      </ConfigProvider>,
    );
  }

  it('loads expected steps and saves expected values with requirement snapshots and tags', async () => {
    const onSaved = vi.fn();
    const onClose = vi.fn();
    renderEditor({ caseItem: fullCase, onClose, onSaved });

    const expectedInput = () => screen.getByPlaceholderText('预期') as HTMLInputElement;
    await waitFor(() => expect(expectedInput().value).toBe('显示登录表单'));
    fireEvent.change(expectedInput(), { target: { value: '显示登录页面' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/update');
    expect(call).toBeTruthy();
    expect(call?.[1]).toMatchObject({
      id: 'c1',
      title: '登录成功',
      steps: [{ action: '打开登录页', expected: '显示登录页面' }],
      tags: ['smoke', 'login'],
      requirements: [{
        id: 'r1', code: 'REQ-1', title: '登录成功',
        documentId: 'doc-1', documentName: '用户文档',
        moduleId: 'mod-1', moduleName: '登录模块',
      }],
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(mocks.notifyCaseChange).toHaveBeenCalled();
  });

  it('shows parent categories in the module tree select and saves a nested module path', async () => {
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/create') {
        return { ok: true, item: { ...fullCase, id: 'c-new', title: payload.title, module: payload.module } };
      }
      return { ok: true };
    });
    const onSaved = vi.fn();
    renderEditor({ caseItem: null, onSaved, modules: ['项目 / 子', '其他'] });

    const moduleInput = document.getElementById('module') as HTMLInputElement;
    expect(moduleInput).toBeTruthy();
    expect(moduleInput.getAttribute('role')).toBe('combobox');
    fireEvent.mouseDown(moduleInput.closest('.ant-select') as HTMLElement);

    const nodeByText = (text: string) =>
      Array.from(document.querySelectorAll('.ant-select-tree-treenode'))
        .find((node) => node.textContent?.trim() === text);
    // Categories start collapsed: first the 未关联需求 group, then nested directories.
    await waitFor(() => expect(nodeByText('未关联需求')).toBeTruthy());
    expect(nodeByText('项目')).toBeUndefined();
    fireEvent.click(
      nodeByText('未关联需求')!.querySelector('.ant-select-tree-switcher') as HTMLElement,
    );
    await waitFor(() => expect(nodeByText('项目')).toBeTruthy());
    expect(nodeByText('其他')).toBeTruthy();
    expect(nodeByText('子')).toBeUndefined();
    // Only last-level directories are selectable: a directory with children just expands.
    expect(nodeByText('项目')!.classList.contains('ant-select-tree-treenode-unselectable')).toBe(true);
    fireEvent.click(nodeByText('项目')!.querySelector('.ant-select-tree-switcher') as HTMLElement);
    await waitFor(() => expect(nodeByText('子')).toBeTruthy());
    const childNode = nodeByText('子')!;
    fireEvent.click(
      (childNode.querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement) || childNode,
    );
    expect(tagTexts()).toEqual(['项目 / 子']);

    const titleInput = screen.getAllByRole('textbox')[0];
    fireEvent.change(titleInput, { target: { value: '下单成功' } });
    fireEvent.change(screen.getByPlaceholderText('操作'), { target: { value: '提交订单' } });
    fireEvent.change(screen.getByPlaceholderText('预期'), { target: { value: '订单创建成功' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/create');
    expect(call?.[1]).toMatchObject({ title: '下单成功', module: '项目 / 子', requirements: [] });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it('groups requirement functional modules under their document category', async () => {
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/create') {
        return { ok: true, item: { ...fullCase, id: 'c-new', title: payload.title, module: payload.module } };
      }
      return { ok: true };
    });
    const onSaved = vi.fn();
    renderEditor({
      caseItem: null,
      onSaved,
      modules: ['8.1 项目管理', '3额'],
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [{ moduleId: 'm1', moduleName: '8.1 项目管理' }],
      }],
    });

    const moduleInput = document.getElementById('module') as HTMLInputElement;
    fireEvent.mouseDown(moduleInput.closest('.ant-select') as HTMLElement);
    const nodeByText = (text: string) =>
      Array.from(document.querySelectorAll('.ant-select-tree-treenode'))
        .filter((node) => node.textContent?.trim() === text);
    await waitFor(() => expect(nodeByText('需求文档A').length).toBeGreaterThan(0));
    expect(nodeByText('未关联需求').length).toBeGreaterThan(0);
    expect(nodeByText('8.1 项目管理')).toHaveLength(0);
    // Categories are marked unselectable: they expand only. (That such rows still read as
    // clickable rather than disabled is the shared rule in _ant.scss, pinned by
    // apps/web/tests/treeSelectExpandOnlyRows.test.ts.)
    expect(
      nodeByText('需求文档A')[0].classList.contains('ant-select-tree-treenode-unselectable'),
    ).toBe(true);

    // Clicking the document category title only expands it: its functional module appears and
    // the field stays unselected.
    const docTitle = nodeByText('需求文档A')[0]
      .querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement;
    fireEvent.click(docTitle);
    await waitFor(() => expect(nodeByText('8.1 项目管理').length).toBeGreaterThan(0));
    expect(
      document.querySelector('.ant-select-tree-treenode-selected'),
    ).toBeNull();
    // Expand 未关联需求: only the custom module stays there, no requirement-module duplicate.
    fireEvent.click(
      nodeByText('未关联需求')[0].querySelector('.ant-select-tree-switcher') as HTMLElement,
    );
    await waitFor(() => expect(nodeByText('3额').length).toBeGreaterThan(0));
    expect(nodeByText('8.1 项目管理')).toHaveLength(1);

    const moduleNode = nodeByText('8.1 项目管理')[0];
    fireEvent.click(
      (moduleNode.querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement) || moduleNode,
    );
    const titleInput = screen.getAllByRole('textbox')[0];
    fireEvent.change(titleInput, { target: { value: '项目列表用例' } });
    fireEvent.change(screen.getByPlaceholderText('操作'), { target: { value: '打开项目列表' } });
    fireEvent.change(screen.getByPlaceholderText('预期'), { target: { value: '展示项目列表' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/create');
    expect(call?.[1]).toMatchObject({ title: '项目列表用例', module: '8.1 项目管理' });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it('typing only searches: a name that matches no row offers nothing to create', async () => {
    // Directories are created in the sidebar tree, never from this dropdown: a typed name
    // without a match has nothing to pick, and is not stored on the case either.
    renderEditor({
      caseItem: null,
      modules: ['登录模块', '订单模块'],
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [{ moduleId: 'm1', moduleName: '账户', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }] }],
      }],
    });
    const moduleInput = openModuleTree();
    await expandRow('需求文档A', '账户');
    fireEvent.click(titleOf('账户'));
    await waitFor(() => expect(nodeByText('登录成功').length).toBeGreaterThan(0));
    fireEvent.click(titleOf('登录成功'));
    expect(tagTexts()).toEqual(['登录成功']);

    fireEvent.change(moduleInput, { target: { value: '新目录 / 子' } });
    await waitFor(() => expect(document.querySelectorAll('.ant-select-tree-treenode')).toHaveLength(0));
    // No "create" row: the dropdown's empty state replaces the list instead of a blank panel.
    expect(document.body.textContent).not.toContain('新建模块');
    expect(document.querySelector('.ant-select-dropdown .ant-empty')).toBeTruthy();
    // A row picked before keeps its label while nothing matches.
    expect(tagTexts()).toEqual(['登录成功']);

    // Narrowing the text back to something that exists restores the rows.
    fireEvent.change(moduleInput, { target: { value: '登录' } });
    await waitFor(() => expect(nodeByText('登录成功').length).toBeGreaterThan(0));

    fillNewCase('下单成功');
    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/create');
    expect(call?.[1]).toMatchObject({
      title: '下单成功',
      module: '账户',
      requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }],
    });
  });

  it('keeps the step add button compact with an accessible name', () => {
    renderEditor({ caseItem: null });
    const add = screen.getByRole('button', { name: '添加步骤' });
    expect(add).toBeTruthy();
    // The compact control is icon-only; the old full-width block button is gone.
    expect(add.textContent).toBe('');
  });

  /** Opens the module tree select; rows start collapsed like the sidebar tree. */
  const openModuleTree = () => {
    const moduleInput = document.getElementById('module') as HTMLInputElement;
    expect(moduleInput).toBeTruthy();
    expect(moduleInput.getAttribute('role')).toBe('combobox');
    fireEvent.mouseDown(moduleInput.closest('.ant-select') as HTMLElement);
    return moduleInput;
  };
  const nodeByText = (text: string) =>
    Array.from(document.querySelectorAll<HTMLElement>('.ant-select-tree-treenode'))
      .filter((node) => node.textContent?.trim() === text);
  const titleOf = (text: string) =>
    nodeByText(text)[0].querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement;
  const expandRow = async (text: string, child: string) => {
    fireEvent.click(nodeByText(text)[0].querySelector('.ant-select-tree-switcher') as HTMLElement);
    await waitFor(() => expect(nodeByText(child).length).toBeGreaterThan(0));
  };
  const tagTexts = () =>
    Array.from(document.querySelectorAll('.tc-module-tag')).map((tag) => tag.textContent?.trim());
  const fillNewCase = (title: string) => {
    fireEvent.change(screen.getAllByRole('textbox')[0], { target: { value: title } });
    fireEvent.change(screen.getByPlaceholderText('操作'), { target: { value: '提交订单' } });
    fireEvent.change(screen.getByPlaceholderText('预期'), { target: { value: '订单创建成功' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
  };

  it('links the requirement points picked in the module tree and takes the module from the first', async () => {
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/create') {
        return { ok: true, item: { ...fullCase, id: 'c-new', title: payload.title, module: payload.module } };
      }
      return { ok: true };
    });
    const onSaved = vi.fn();
    renderEditor({
      caseItem: null,
      onSaved,
      modules: [],
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [{
          moduleId: 'm1',
          moduleName: '登录模块',
          requirements: [
            { id: 'r1', code: 'REQ-1', title: '登录成功' },
            { id: 'r2', code: 'REQ-2', title: '密码错误提示' },
          ],
        }],
      }],
    });
    openModuleTree();
    await waitFor(() => expect(nodeByText('需求文档A').length).toBeGreaterThan(0));
    await expandRow('需求文档A', '登录模块');

    // A functional module that holds requirement points is an expanding row: clicking its title
    // shows the points and selects nothing.
    expect(
      nodeByText('登录模块')[0].classList.contains('ant-select-tree-treenode-unselectable'),
    ).toBe(true);
    expect(nodeByText('登录成功')).toHaveLength(0);
    fireEvent.click(titleOf('登录模块'));
    await waitFor(() => expect(nodeByText('登录成功').length).toBeGreaterThan(0));
    expect(tagTexts()).toEqual([]);

    // The dropdown is the one place the association is made: several points, one dropdown.
    fireEvent.click(titleOf('登录成功'));
    fireEvent.click(titleOf('密码错误提示'));
    expect(tagTexts()).toEqual(['登录成功', '密码错误提示']);
    // The dropdown itself carries the 「关联需求」 label: it is the only control with that
    // label, and it is the module tree select — no second, standalone linked-requirement picker.
    expect(screen.getAllByLabelText('关联需求')).toHaveLength(1);
    expect(screen.getByLabelText('关联需求')).toBe(document.getElementById('module'));

    fillNewCase('登录用例');
    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/create');
    expect(call?.[1]).toMatchObject({
      title: '登录用例',
      module: '登录模块',
      requirements: [{
        id: 'r1', code: 'REQ-1', title: '登录成功',
        documentId: 'doc-1', documentName: '需求文档A', moduleId: 'm1', moduleName: '登录模块',
      }, {
        id: 'r2', code: 'REQ-2', title: '密码错误提示',
        documentId: 'doc-1', documentName: '需求文档A', moduleId: 'm1', moduleName: '登录模块',
      }],
    });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
  });

  it('finds a requirement point by its code, title or "module / title" while typing', async () => {
    renderEditor({
      caseItem: null,
      modules: [],
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [{ moduleId: 'm1', moduleName: '登录模块', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }] }],
      }],
    });
    const moduleInput = openModuleTree();
    fireEvent.change(moduleInput, { target: { value: 'req-1' } });
    await waitFor(() => expect(nodeByText('登录成功').length).toBeGreaterThan(0));

    fireEvent.change(moduleInput, { target: { value: '登录成功' } });
    expect(nodeByText('登录成功').length).toBeGreaterThan(0);
    fireEvent.change(moduleInput, { target: { value: '登录模块 / 登录成功' } });
    expect(nodeByText('登录成功').length).toBeGreaterThan(0);

    // Picking a match keeps the typed text, so more matches can be picked in a row.
    fireEvent.click(titleOf('登录成功'));
    expect(tagTexts()).toEqual(['登录成功']);
    expect(moduleInput.value).toBe('登录模块 / 登录成功');
    expect(nodeByText('登录成功').length).toBeGreaterThan(0);
  });

  it('sends an untouched module selection back exactly as stored', async () => {
    // Module empty while linking a point of 登录模块: re-deriving the selection would fill the
    // module and turn a no-op save into an edit.
    const stored: TestCase = { ...fullCase, module: '' };
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: stored };
      if (action === 'ai/improve-get') return { item: null };
      return {};
    });
    renderEditor({
      caseItem: stored,
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '用户文档',
        modules: [{ moduleId: 'mod-1', moduleName: '登录模块', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }] }],
      }],
    });
    await waitFor(() => expect(screen.getByDisplayValue('登录成功')).toBeTruthy());
    expect(tagTexts()).toEqual(['登录成功']);
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/update');
    expect(call?.[1]).toMatchObject({
      id: 'c1',
      module: '',
      requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功', moduleId: 'mod-1', moduleName: '登录模块' }],
    });
  });

  it('keeps the stored link order on an untouched save although the tree lists the points otherwise', async () => {
    const link = (id: string, code: string, title: string): ReqSnapshot => ({
      id, code, title, documentId: 'doc-1', documentName: '用户文档', moduleId: 'mod-1', moduleName: '登录模块',
    });
    const stored: TestCase = {
      ...fullCase, requirements: [link('r2', 'REQ-2', '验证码登录'), link('r1', 'REQ-1', '账号密码登录')],
    };
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: stored };
      if (action === 'ai/improve-get') return { item: null };
      return {};
    });
    renderEditor({
      caseItem: stored,
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '用户文档',
        modules: [{
          moduleId: 'mod-1',
          moduleName: '登录模块',
          requirements: [{ id: 'r1', code: 'REQ-1', title: '账号密码登录' }, { id: 'r2', code: 'REQ-2', title: '验证码登录' }],
        }],
      }],
    });
    await waitFor(() => expect(tagTexts().sort()).toEqual(['账号密码登录', '验证码登录']));
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/update');
    // The server compares links in order: what comes back is the stored order, not the tree's.
    expect((call?.[1] as { requirements: { id: string }[] }).requirements.map((ref) => ref.id))
      .toEqual(['r2', 'r1']);
  });

  it('shows the stored selection as tags and drops the link when its tag is removed', async () => {
    // A case filed in a module directory while linking a requirement of another module.
    const stored: TestCase = { ...fullCase, module: '回归测试' };
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: stored };
      if (action === 'ai/improve-get') return { item: null };
      return {};
    });
    renderEditor({ caseItem: stored, modules: ['回归测试'] });
    await waitFor(() => expect(tagTexts()).toEqual(['登录成功', '回归测试']));

    fireEvent.click(
      document.querySelector('.tc-module-tag .ant-tag-close-icon') as HTMLElement,
    );
    await waitFor(() => expect(tagTexts()).toEqual(['回归测试']));
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/update');
    expect(call?.[1]).toMatchObject({ id: 'c1', module: '回归测试', requirements: [] });
  });

  it('replaces the selected directory when another one is picked, keeping the points', async () => {
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/create') {
        return { ok: true, item: { ...fullCase, id: 'c-new', title: payload.title, module: payload.module } };
      }
      return { ok: true };
    });
    renderEditor({
      caseItem: null,
      modules: ['回归', '冒烟'],
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '需求文档A',
        modules: [{ moduleId: 'm1', moduleName: '登录模块', requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }] }],
      }],
    });
    openModuleTree();
    await expandRow('需求文档A', '登录模块');
    fireEvent.click(titleOf('登录模块'));
    await waitFor(() => expect(nodeByText('登录成功').length).toBeGreaterThan(0));
    fireEvent.click(titleOf('登录成功'));
    await expandRow('未关联需求', '回归');
    fireEvent.click(titleOf('回归'));
    fireEvent.click(titleOf('冒烟'));

    // A case has one module: the last directory picked wins, the linked point stays.
    expect(tagTexts()).toEqual(['登录成功', '冒烟']);
    fillNewCase('冒烟用例');
    await waitFor(() => expect(mocks.write).toHaveBeenCalled());
    const call = mocks.write.mock.calls.find(([action]) => action === 'cases/create');
    expect(call?.[1]).toMatchObject({
      title: '冒烟用例',
      module: '冒烟',
      requirements: [{ id: 'r1', code: 'REQ-1', title: '登录成功' }],
    });
  });

  it('keeps a linked requirement the catalog no longer lists as a removable tag', async () => {
    const gone: TestCase = {
      ...fullCase,
      module: '',
      requirements: [{
        ...fullCase.requirements![0],
        title: '已下线的登录点',
        change: { state: 'deleted' },
      }],
    };
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: gone };
      if (action === 'ai/improve-get') return { item: null };
      return {};
    });
    renderEditor({
      caseItem: gone,
      moduleDocs: [{
        documentId: 'doc-1',
        documentName: '用户文档',
        modules: [{ moduleId: 'mod-1', moduleName: '登录模块' }],
      }],
    });
    // The tag shows the snapshot title (struck through, it is deleted), never the raw key.
    const tag = await waitFor(() => {
      const node = document.querySelector('.tc-module-tag') as HTMLElement;
      expect(node.textContent?.trim()).toBe('已下线的登录点');
      return node;
    });
    expect(tag.classList.contains('tc-req-tag--deleted')).toBe(true);
    expect(tag.textContent).not.toContain('__req__');
  });

  it('reviews saved AI suggestions in place without stacking a second dialog', async () => {
    mocks.loadStoredImprove.mockResolvedValue({
      suggestions: [{ field: 'title', reason: '更清晰', value: '新标题' }],
      summary: '整体不错',
      warnings: [],
    });
    renderEditor({ caseItem: fullCase });
    await waitFor(() => expect(screen.getByDisplayValue('登录成功')).toBeTruthy());

    fireEvent.click(screen.getByRole('button', { name: /AI 优化/ }));
    await waitFor(() => expect(screen.getByText('新标题')).toBeTruthy());
    expect(screen.getByText('整体不错')).toBeTruthy();
    expect(screen.getByText('当前')).toBeTruthy();
    expect(screen.getByText('优化后')).toBeTruthy();
    expect(screen.getByRole('button', { name: /返回编辑/ })).toBeTruthy();
    // Same dialog, second mode: no nested modal over the editor.
    expect(document.querySelectorAll('.ant-modal')).toHaveLength(1);

    fireEvent.click(screen.getByRole('button', { name: /返回编辑/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: /保\s*存/ })).toBeTruthy());
    expect(screen.queryByText('整体不错')).toBeNull();
  });

  it('restores a summary-only saved review without re-running the model', async () => {
    mocks.loadStoredImprove.mockResolvedValue({
      suggestions: [],
      summary: '无需修改',
      warnings: [],
    });
    renderEditor({ caseItem: fullCase });
    await waitFor(() => expect(screen.getByDisplayValue('登录成功')).toBeTruthy());

    fireEvent.click(screen.getByRole('button', { name: /AI 优化/ }));
    await waitFor(() => expect(screen.getByText('无需修改')).toBeTruthy());
    expect(screen.getByText('AI 没有给出优化建议')).toBeTruthy();
    expect(mocks.aiComplete).not.toHaveBeenCalled();
  });

  it('saves dirty edits before AI runs, shows step diffs inline, and applies the chosen fields', async () => {
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/prepare-improve') return { systemPrompt: 'sys', prompt: 'prompt' };
      if (action === 'ai/improve-begin') return { ok: true, caseId: 'c1' };
      if (action === 'ai/improve-finish') {
        return {
          suggestions: [
            { field: 'steps', reason: '补充预期', value: [{ action: '打开登录页', expected: '显示登录页' }] },
            { field: 'title', reason: '更清晰', value: '新标题' },
          ],
          summary: '整体不错',
          warnings: [],
        };
      }
      return {};
    });
    mocks.aiComplete.mockResolvedValue({ text: '整体不错' });
    const appliedCase: TestCase = {
      ...fullCase,
      title: '新标题',
      steps: [{ no: 1, action: '打开登录页', expected: '显示登录页' }],
    };
    mocks.write.mockImplementation(async (action: string, payload: Record<string, unknown>) => {
      if (action === 'cases/update') return { ok: true, item: { ...fullCase, ...payload } };
      if (action === 'cases/apply-improve') return { ok: true, item: appliedCase };
      return { ok: true };
    });
    renderEditor({ caseItem: fullCase });
    await waitFor(() => expect(screen.getByDisplayValue('登录成功')).toBeTruthy());

    fireEvent.change(screen.getByDisplayValue('登录成功'), { target: { value: '暂存标题' } });
    fireEvent.click(screen.getByRole('button', { name: /AI 优化/ }));
    await waitFor(() => expect(screen.getByText('补充预期')).toBeTruthy());
    expect(mocks.write.mock.calls.some(([action]) => action === 'cases/update')).toBe(true);
    expect(mocks.prepare.mock.calls.some(([action]) => action === 'ai/prepare-improve')).toBe(true);
    expect(mocks.prepare.mock.calls.some(([action]) => action === 'ai/improve-begin')).toBe(true);
    expect(mocks.aiComplete.mock.calls[0]?.[0]).toMatchObject({
      enablePluginReadTools: true,
      maxIters: 12,
    });
    const finishCall = mocks.prepare.mock.calls.find(([action]) => action === 'ai/improve-finish');
    expect(finishCall?.[1]).toMatchObject({ caseId: 'c1', summary: '整体不错' });

    const beforeStep = document.querySelector('.tc-ai-steps-cell--before');
    const afterStep = document.querySelector('.tc-ai-steps-cell--after');
    expect(beforeStep?.textContent).toContain('打开登录页 → 显示登录表单');
    expect(afterStep?.textContent).toContain('打开登录页 → 显示登录页');

    fireEvent.click(screen.getByRole('button', { name: /全部采纳/ }));
    await waitFor(() => expect(
      mocks.write.mock.calls.some(([action]) => action === 'cases/apply-improve'),
    ).toBe(true));
    const applyCall = mocks.write.mock.calls.find(([action]) => action === 'cases/apply-improve');
    expect(applyCall?.[1]).toMatchObject({
      caseId: 'c1',
      fields: {
        steps: [{ action: '打开登录页', expected: '显示登录页' }],
        title: '新标题',
      },
    });
    await waitFor(() => expect(screen.getByDisplayValue('新标题')).toBeTruthy());
    expect(mocks.write.mock.calls.some(([action]) => action === 'cases/apply-improve')).toBe(true);
  });
});
