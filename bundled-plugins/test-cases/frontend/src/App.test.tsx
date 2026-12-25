import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import App from './App';
import { getCopy } from './i18n';
import type { CaseStats, TestCase } from './types';

const mocks = vi.hoisted(() => ({
  read: vi.fn(async () => ({ items: [], total: 0, tree: { requirements: [], truncated: false } })),
  deleteCase: vi.fn(async () => undefined),
}));

const item: TestCase = {
  id: 'c1',
  code: 'TC-0001',
  title: 'Login works',
  module: 'Login',
  priority: 'P1',
  status: 'approved',
  preconditions: '',
  steps: [],
  remark: '',
  tags: [],
  createdBy: 'Tester',
  updatedAt: '',
  versionId: 'pv-1',
};

const casesState = {
  items: [item],
  total: 1,
  page: 1,
  pageSize: 20,
  loading: false,
  error: '',
  modules: [],
  tree: [],
  treeTruncated: false,
  moduleTree: null,
  moduleFilter: null,
  selectModule: vi.fn(),
  placeholder: null,
  stats: null as CaseStats | null,
  keyword: '',
  priorities: [],
  statuses: [] as string[],
  requirementIds: [],
  selectedIds: new Set<string>(),
  setKeywordDebounced: vi.fn(),
  setPriorities: vi.fn(),
  setStatuses: vi.fn(),
  selectRequirements: vi.fn(),
  toggleSelect: vi.fn(),
  selectAll: vi.fn(),
  clearSelection: vi.fn(),
  changePage: vi.fn(),
  changePageSize: vi.fn(),
  refresh: vi.fn(),
};

// The host mock is frozen per test file; tests flip the scope through this box.
const hostState = { scopePref: 'current' as 'current' | 'all' };

vi.mock('./hooks/useHost', async () => {
  const { getCopy: copy } = await import('./i18n');
  return {
    useHost: () => ({
      ready: true,
      lang: 'zh' as const,
      dark: false,
      t: copy('zh'),
      surface: 'page' as const,
      projectId: 'p-1',
      projectName: 'Project',
      versionId: 'pv-1',
      versionName: 'v1.0.0',
      versions: [{ id: 'pv-1', name: 'v1.0.0', status: 'active' }],
      versionNames: { 'pv-1': 'v1.0.0' },
      scopePref: hostState.scopePref,
      canWrite: true,
      readOnlyReasonKey: '',
      navigation: null,
      refresh: vi.fn(),
      onDataChanged: () => () => {},
    }),
  };
});

vi.mock('./pages/test-cases/hooks/useCases', () => ({
  useCaseList: () => casesState,
  batchReview: vi.fn(),
  batchDelete: vi.fn(),
  deleteCase: mocks.deleteCase,
}));

vi.mock('./api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./api')>();
  return {
    ...actual,
    read: mocks.read,
    resolveError: () => 'failed',
    requirementsAvailable: vi.fn(async () => false),
    uiAutomationAvailable: vi.fn(async () => false),
    fetchRequirementsByIds: vi.fn(async () => []),
  };
});

vi.mock('./pages/test-cases/components/CaseTable', () => ({
  CaseTable: (props: {
    items: TestCase[];
    onDelete: (item: TestCase) => void;
  }) => (
    <button type="button" onClick={() => props.onDelete(props.items[0])}>
      delete-case
    </button>
  ),
}));
vi.mock('./pages/test-cases/components/CaseTree', () => ({ CaseTree: () => null }));
vi.mock('./pages/test-cases/components/CaseEditor', () => ({ CaseEditor: () => null }));
vi.mock('./pages/test-cases/components/ReviewModal', () => ({ ReviewModal: () => null }));
vi.mock('./pages/test-cases/components/ImportModal', () => ({ ImportModal: () => null }));
vi.mock('./pages/test-cases/components/AiGenerate', () => ({ AiGenerate: () => null }));

describe('App', () => {
  afterEach(() => {
    hostState.scopePref = 'current';
    casesState.stats = null;
  });

  it('opens the delete confirmation inside the AntdApp provider and deletes the case', async () => {
    const t = getCopy('zh');
    render(<App />);

    fireEvent.click(screen.getByText('delete-case'));
    expect((await screen.findAllByText(t.deleteCaseTitle)).length).toBeGreaterThan(0);
    expect(screen.getByText(t.deleteCaseMsg(item.code))).toBeTruthy();

    // ConfirmDialog 基于 AppDialog：确认键在 footer 里且为 danger 主键（焦点落「取消」是
    // AppDialog 的既有行为，依赖过渡结束回调，jsdom 里不可断言）。
    const cancelButton = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer [data-autofocus]',
    );
    expect(cancelButton).toBeTruthy();

    const confirmButton = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer .ant-btn-primary',
    );
    expect(confirmButton).toBeTruthy();
    fireEvent.click(confirmButton as HTMLButtonElement);
    await waitFor(() => expect(mocks.deleteCase).toHaveBeenCalledWith('c1'));
  });

  it('toggles the stat chips from the stats bar', async () => {
    hostState.scopePref = 'all';
    casesState.stats = { total: 1, pending: 1, approved: 0, rejected: 0 };
    const t = getCopy('zh');
    render(<App />);

    fireEvent.click(screen.getByText(t.statsPending));
    expect(casesState.setStatuses).toHaveBeenCalledWith(['pending']);
    fireEvent.click(screen.getByText(t.statsApproved));
    expect(casesState.setStatuses).toHaveBeenCalledWith(['approved']);
    fireEvent.click(screen.getByText(t.statsRejected));
    expect(casesState.setStatuses).toHaveBeenCalledWith(['rejected']);
  });
});
