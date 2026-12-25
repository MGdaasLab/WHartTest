import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useCaseList } from './useCases';
import { getCopy } from '../../../i18n';
import type { TestCase, RequirementDocCatalog } from '../../../types';

const mocks = vi.hoisted(() => ({
  read: vi.fn(),
  write: vi.fn(),
  resolveError: vi.fn((error: unknown) => String(error)),
  resolveRequirementCoords: vi.fn(async () => undefined),
  getRequirementCoords: vi.fn(() => ({})),
  fetchRequirementDocs: vi.fn(async (): Promise<RequirementDocCatalog[]> => []),
}));

vi.mock('../../../api', () => mocks);

const item = (id: string): TestCase => ({
  id,
  code: id.toUpperCase(),
  title: `Case ${id}`,
  module: 'Login',
  priority: 'P1',
  status: 'pending',
  preconditions: '',
  steps: [],
  remark: '',
  tags: [],
  createdBy: 'Tester',
  updatedAt: '',
  versionId: 'pv-1',
  requirements: [],
});

const responseData = () => ({
  items: [item('c1'), item('c2')],
  total: 7,
  returned: 2,
  modules: ['Login', 'Profile'],
  tree: { requirements: [], truncated: false },
  stats: { total: 7, pending: 3, approved: 4, rejected: 0 },
  moduleTree: {
    modules: [
      { name: 'Login / Password', count: 2 },
      { name: 'Profile', count: 1 },
    ],
    unclassified: 1,
  },
});

describe('useCaseList', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.read.mockResolvedValue(responseData());
    mocks.getRequirementCoords.mockReset();
    mocks.getRequirementCoords.mockReturnValue({});
    mocks.fetchRequirementDocs.mockReset();
    mocks.fetchRequirementDocs.mockResolvedValue([]);
  });

  it('loads the first server page with tree and directory index', async () => {
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));

    await waitFor(() => expect(result.current.items).toHaveLength(2));
    expect(result.current.total).toBe(7);
    expect(mocks.read).toHaveBeenCalledWith('cases/list', expect.objectContaining({
      page: 1,
      pageSize: 20,
      withTree: true,
      withStats: true,
      withModuleTree: true,
    }));
    expect(result.current.stats).toEqual({ total: 7, pending: 3, approved: 4, rejected: 0 });
    expect(result.current.moduleTree).toEqual({
      modules: [
        { name: 'Login / Password', count: 2 },
        { name: 'Profile', count: 1 },
      ],
      unclassified: 1,
    });
  });

  it('filters by module subtree / unclassified and clears the requirement selection', async () => {
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.items).toHaveLength(2));

    act(() => result.current.selectRequirements(['r1']));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ requirementIds: ['r1'] }),
    ));

    act(() => result.current.selectModule({ kind: 'subtree', path: 'Login' }));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ moduleSubtree: 'Login', page: 1 }),
    ));
    expect(result.current.moduleFilter).toEqual({ kind: 'subtree', path: 'Login' });
    expect(result.current.requirementIds).toEqual([]);
    const calls = mocks.read.mock.calls;
    const lastParams = calls[calls.length - 1]?.[1] as Record<string, unknown>;
    expect(lastParams.requirementIds).toBeUndefined();

    act(() => result.current.selectModule({ kind: 'unclassified' }));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ unclassified: true }),
    ));

    act(() => result.current.selectRequirements(['r2']));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ requirementIds: ['r2'] }),
    ));
    expect(result.current.moduleFilter).toBeNull();
  });

  it('merges live requirement coordinates and revision tags into the tree index', async () => {
    mocks.read.mockResolvedValue({
      ...responseData(),
      tree: {
        requirements: [{
          id: 'r1',
          code: 'REQ-1',
          title: 'Login requirement',
          documentId: '',
          documentName: '',
          moduleId: '',
          moduleName: '',
          count: 1,
          change: '',
        }],
        truncated: false,
      },
    });
    mocks.getRequirementCoords.mockReturnValue({
      documentId: 'doc-1',
      documentName: 'Login PRD',
      moduleId: 'mod-1',
      moduleName: 'Auth',
      changeTag: 'modified',
      archived: false,
    });
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.tree).toHaveLength(1));
    await waitFor(() =>
      expect(result.current.tree[0].modules[0].requirements[0].changeTag).toBe('modified'),
    );
    expect(result.current.tree[0].documentName).toBe('Login PRD');
  });

  it('regroups requirements by live coords when the module association was removed', async () => {
    // 需求侧的实时真值优先：模块删除后 coords 的归属值变空，树不能回退到关联那一刻的
    // 快照名（幽灵文档 / 模块），要改挂在「未挂文档」分组下。
    mocks.read.mockResolvedValue({
      ...responseData(),
      tree: {
        requirements: [{
          id: 'r1',
          code: 'REQ-1',
          title: 'Login requirement',
          documentId: 'doc-ghost',
          documentName: 'Ghost PRD',
          moduleId: 'mod-1',
          moduleName: 'Ghost module',
          count: 1,
          change: '',
        }],
        truncated: false,
      },
    });
    mocks.getRequirementCoords.mockReturnValue({
      documentId: '',
      documentName: '',
      moduleId: '',
      moduleName: '',
      changeTag: '',
      archived: false,
    });
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.tree).toHaveLength(1));
    expect(result.current.tree[0].documentId).toBe('');
    expect(result.current.tree[0].documentName).toBe(getCopy('zh').noDocument);
  });

  it('hides requirements that coords report as archived', async () => {
    mocks.read.mockResolvedValue({
      ...responseData(),
      tree: {
        requirements: [{
          id: 'r1',
          code: 'REQ-1',
          title: 'Login requirement',
          documentId: 'doc-1',
          documentName: 'Login PRD',
          moduleId: '',
          moduleName: '',
          count: 1,
          change: '',
        }],
        truncated: false,
      },
    });
    mocks.getRequirementCoords.mockReturnValue({
      documentId: 'doc-1',
      documentName: 'Login PRD',
      moduleId: '',
      moduleName: '',
      changeTag: '',
      archived: true,
    });
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.tree).toHaveLength(0));
  });

  it('drops the stats block when the response fails and recovers on refresh', async () => {
    mocks.read.mockRejectedValueOnce(new Error('boom'));
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.error).not.toBe(''));
    expect(result.current.stats).toBeNull();

    await act(async () => result.current.refresh());
    await waitFor(() => expect(result.current.stats).not.toBeNull());
    expect(result.current.error).toBe('');
  });

  it('requests the selected server page and resets current-page selection', async () => {
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.items).toHaveLength(2));

    act(() => result.current.toggleSelect('c1'));
    expect(result.current.selectedIds.has('c1')).toBe(true);

    act(() => result.current.changePage(2));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 2, pageSize: 20 }),
    ));
    expect(result.current.page).toBe(2);
    expect(result.current.selectedIds.size).toBe(0);
  });

  it('keeps documents and functional modules from Requirements Management even without cases', async () => {
    mocks.read.mockResolvedValue({ ...responseData(), tree: { requirements: [], truncated: false } });
    mocks.fetchRequirementDocs.mockResolvedValue([
      {
        documentId: 'doc-1',
        documentName: 'Login PRD',
        modules: [
          { moduleId: 'mod-1', moduleName: 'Login module' },
          { moduleId: 'mod-2', moduleName: 'Empty module' },
        ],
      },
    ]);
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.tree).toHaveLength(1));
    expect(mocks.fetchRequirementDocs).toHaveBeenCalledWith({ projectVersionId: 'pv-1' });
    expect(result.current.tree[0].documentName).toBe('Login PRD');
    expect(result.current.tree[0].modules.map((mod) => mod.moduleName)).toEqual([
      'Empty module',
      'Login module',
    ]);
    expect(result.current.tree[0].modules[0].requirements).toEqual([]);
    expect(result.current.moduleDocs).toHaveLength(1);
    expect(result.current.moduleDocs[0].documentName).toBe('Login PRD');
  });

  it('reloads when the host version scope changes', async () => {
    const { rerender } = renderHook(
      ({ scopePref }: { scopePref: 'current' | 'all' }) =>
        useCaseList('zh', getCopy('zh'), 'pv-1', true, scopePref),
      { initialProps: { scopePref: 'all' as 'current' | 'all' } },
    );
    await waitFor(() => expect(mocks.read).toHaveBeenCalledTimes(1));

    rerender({ scopePref: 'current' });
    await waitFor(() => expect(mocks.read).toHaveBeenCalledTimes(2));
  });

  it('does not query while disabled and starts once enabled', async () => {
    const { result, rerender } = renderHook(
      ({ enabled }: { enabled: boolean }) => useCaseList('zh', getCopy('zh'), 'pv-1', enabled),
      { initialProps: { enabled: false } },
    );

    await act(async () => {});
    expect(result.current.loading).toBe(false);
    expect(mocks.read).not.toHaveBeenCalled();

    rerender({ enabled: true });
    await waitFor(() => expect(result.current.items).toHaveLength(2));
    expect(mocks.read).toHaveBeenCalledTimes(1);
  });

  it('sends server sort params, resets page on sort change and preserves sort across pages', async () => {
    const { result } = renderHook(() => useCaseList('zh', getCopy('zh'), 'pv-1'));
    await waitFor(() => expect(result.current.items).toHaveLength(2));
    expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 1, pageSize: 20, sortBy: 'code', sortDir: 'asc' }),
    );

    act(() => result.current.changePage(2));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 2, sortBy: 'code', sortDir: 'asc' }),
    ));

    act(() => result.current.changeSort('title', 'desc'));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 1, sortBy: 'title', sortDir: 'desc' }),
    ));

    act(() => result.current.changePage(3));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 3, sortBy: 'title', sortDir: 'desc' }),
    ));

    act(() => result.current.changePageSize(50));
    await waitFor(() => expect(mocks.read).toHaveBeenLastCalledWith(
      'cases/list',
      expect.objectContaining({ page: 1, pageSize: 50, sortBy: 'title', sortDir: 'desc' }),
    ));
  });
});
