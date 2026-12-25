import React from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { TestCasesPage } from './TestCasesPage';
import { getCopy } from '../../i18n';
import type { CaseStats, ModuleIndex, TestCase, TreeDocNode, RequirementCandidate } from '../../types';

const t = getCopy('zh');

const mocks = vi.hoisted(() => ({
  read: vi.fn(),
  downloadFile: vi.fn(async () => undefined),
  resetRequirementCoords: vi.fn(),
  navigateToPlugin: vi.fn(async () => undefined),
  uiAutomationAvailable: vi.fn(async () => false),
  requirementsAvailable: vi.fn(async () => false),
  fetchRequirementsByIds: vi.fn(async (_ids?: string[]) => [] as RequirementCandidate[]),
  prepare: vi.fn(async (): Promise<unknown> => ({ job: null })),
}));

// AppDialog / ConfirmDialog read the host context for their bilingual chrome; the page under
// test receives its host through props, so a minimal context stub is enough here.
vi.mock('../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));
vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return {
    ...actual,
    read: mocks.read,
    downloadFile: mocks.downloadFile,
    requirementsAvailable: mocks.requirementsAvailable,
    uiAutomationAvailable: mocks.uiAutomationAvailable,
    navigateToPlugin: mocks.navigateToPlugin,
    UI_AUTOMATION_PLUGIN_ID: 'com.wharttest.ui-automation',
    fetchRequirementsByIds: mocks.fetchRequirementsByIds,
    resetRequirementCoords: mocks.resetRequirementCoords,
    prepare: mocks.prepare,
  };
});

const deepCase: TestCase = {
  id: 'c-deep',
  code: 'TC-0042',
  title: '深链用例',
  module: '登录模块',
  priority: 'P1',
  status: 'pending',
  preconditions: '',
  steps: [],
  remark: '',
  tags: [],
  createdBy: '',
  updatedAt: '',
  versionId: 'pv-1',
  requirements: [],
};

const casesState = {
  items: [] as TestCase[],
  total: 0,
  page: 1,
  pageSize: 20,
  loading: false,
  error: '',
  tree: [] as TreeDocNode[],
  treeTruncated: false,
  moduleTree: null as ModuleIndex | null,
  moduleFilter: null,
  selectModule: vi.fn(),
  placeholder: null,
  stats: null as CaseStats | null,
  keyword: '',
  priorities: [] as string[],
  statuses: [] as string[],
  requirementIds: [] as string[],
  selectedIds: new Set<string>(),
  setKeywordDebounced: vi.fn(),
  setPriorities: vi.fn(),
  setStatuses: vi.fn(),
  selectRequirements: vi.fn(),
  selectPlaceholder: vi.fn(),
  toggleSelect: vi.fn(),
  selectAll: vi.fn(),
  clearSelection: vi.fn(),
  changePage: vi.fn(),
  changePageSize: vi.fn(),
  refresh: vi.fn(),
};

vi.mock('./hooks/useCases', () => ({
  useCaseList: () => casesState,
  batchReview: vi.fn(),
  batchDelete: vi.fn(),
  deleteCase: vi.fn(),
}));

// The editor stub exposes what the page passed in, so the deep-link assertion does not
// depend on the real dialog's jsdom behaviour.
const editorProps = vi.hoisted(() => ({ last: vi.fn() }));
vi.mock('./components/CaseEditor', () => ({
  CaseEditor: (props: { open: boolean; caseItem: { id: string } | null }) => {
    editorProps.last(props);
    return props.open ? <div data-testid="editor-stub">{props.caseItem?.id ?? 'new'}</div> : null;
  },
}));
vi.mock('./components/CaseTree', () => ({ CaseTree: () => null }));
vi.mock('./components/CaseTable', () => ({ CaseTable: () => null }));
vi.mock('./components/ReviewModal', () => ({ ReviewModal: () => null }));
vi.mock('./components/ImportModal', () => ({ ImportModal: () => null }));
// The sync handoff carries the prepared candidates through syncRequest; the stub exposes what
// the page passed in so the scope assertion does not depend on the real dialog's jsdom run.
const aiGenProps = vi.hoisted(() => ({ last: vi.fn() }));
vi.mock('./components/AiGenerate', () => ({
  AiGenerate: (props: {
    syncRequest?: { candidates: Array<{ id: string; changeReason?: string }> } | null;
  }) => {
    aiGenProps.last(props);
    return null;
  },
}));

function makeHost(overrides: Record<string, unknown> = {}) {
  return {
    ready: true,
    lang: 'zh' as const,
    dark: false,
    t,
    surface: 'page' as const,
    projectId: 'p-1',
    projectName: 'Project',
    versionId: 'pv-1',
    versionName: 'v1.0.0',
    versions: [{ id: 'pv-1', name: 'v1.0.0', status: 'active' }],
    versionNames: { 'pv-1': 'v1.0.0' },
    scopePref: 'current' as const,
    canWrite: true,
    readOnlyReasonKey: '',
    navigation: null,
    cardSize: 'medium',
    refresh: vi.fn(),
    onDataChanged: vi.fn(() => () => {}),
    ...overrides,
  };
}

describe('TestCasesPage host deep links', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    editorProps.last.mockClear();
    casesState.selectRequirements.mockClear();
    casesState.selectModule.mockClear();
    casesState.moduleTree = null;
    casesState.moduleFilter = null;
    casesState.placeholder = null;
    casesState.keyword = '';
    casesState.priorities = [];
    casesState.statuses = [];
    casesState.requirementIds = [];
  });

  it('opens the editor for navigation.caseId by reading the case by id', async () => {
    mocks.read.mockImplementation(async (action: string, params: Record<string, unknown>) => {
      if (action === 'cases/get') {
        expect(params).toMatchObject({ id: 'c-deep' });
        return { item: deepCase };
      }
      return {};
    });
    const host = makeHost({ navigation: { caseId: 'c-deep' } });
    render(<AntdApp><TestCasesPage host={host} /></AntdApp>);

    await waitFor(() => expect(editorProps.last).toHaveBeenCalled());
    const props = editorProps.last.mock.calls[editorProps.last.mock.calls.length - 1][0] as {
      open: boolean;
      caseItem: { id: string } | null;
    };
    expect(props.open).toBe(true);
    expect(props.caseItem?.id).toBe('c-deep');
  });

  it('reports a missing deep-linked case instead of failing silently', async () => {
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'cases/get') return { item: null };
      return {};
    });
    const host = makeHost({ navigation: { caseId: 'c-missing' } });
    render(<AntdApp><TestCasesPage host={host} /></AntdApp>);

    // The editor never opens; the failure surfaces as a message toast.
    await waitFor(() => expect(document.querySelector('.ant-message')).toBeTruthy());
    await new Promise((resolve) => setTimeout(resolve, 20));
    const calls = editorProps.last.mock.calls as unknown as [
      { open: boolean; caseItem: { id: string } | null },
    ][];
    for (const [props] of calls) expect(props.open).toBe(false);
  });

  it("hands the editor every directory of the scope, not the filtered list's modules", async () => {
    // The page list is filtered (keyword / status); its `modules` would only name the
    // directories the matching cases sit in. A new case can be filed anywhere, so the editor
    // reads the scope-wide directory index the sidebar tree is built from.
    casesState.moduleTree = {
      modules: [
        { name: '回归 / 冒烟', count: 2 },
        { name: '回归 / 全量', count: 0 },
        { name: '支付', count: 1 },
      ],
      unclassified: 0,
    };
    const host = makeHost({ navigation: { caseId: 'c-deep' } });
    mocks.read.mockImplementation(async (action: string) => (
      action === 'cases/get' ? { item: deepCase } : {}
    ));
    render(<AntdApp><TestCasesPage host={host} /></AntdApp>);

    await waitFor(() => expect(editorProps.last).toHaveBeenCalled());
    const props = editorProps.last.mock.calls[editorProps.last.mock.calls.length - 1][0] as {
      modules: string[];
    };
    expect(props.modules).toEqual(['回归', '回归 / 冒烟', '回归 / 全量', '支付']);
  });

  it('filters the list to navigation.reqId once per distinct target', async () => {
    const host = makeHost({ navigation: { reqId: 'r-7' } });
    const view = render(<AntdApp><TestCasesPage host={host} /></AntdApp>);
    await waitFor(() => expect(casesState.selectRequirements).toHaveBeenCalledWith(['r-7']));

    // A context re-push with the same values (new object, same target) must not re-consume.
    view.rerender(<AntdApp><TestCasesPage host={makeHost({ navigation: { reqId: 'r-7' } })} /></AntdApp>);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(casesState.selectRequirements).toHaveBeenCalledTimes(1);
  });
});

describe('TestCasesPage host.dataChanged', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.resetRequirementCoords.mockClear();
    casesState.refresh.mockClear();
  });

  it('drops the requirement-coords cache and silently refetches when the host signals data changes', async () => {
    const holder: { fn?: (payload: Record<string, unknown>) => void } = {};
    const host = makeHost({
      onDataChanged: vi.fn((cb: (payload: Record<string, unknown>) => void) => {
        holder.fn = cb;
        return () => {
          holder.fn = undefined;
        };
      }),
    });
    render(<AntdApp><TestCasesPage host={host} /></AntdApp>);

    // 页面挂载即订阅宿主的弱通知，并且先丢弃一次需求坐标缓存（WHTEST-2228：页面打开期间
    // 需求侧不经对话工具的变更不派发通知，进页面必须取实时真值）
    await waitFor(() => expect(host.onDataChanged).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(typeof holder.fn).toBe('function'));
    await waitFor(() => expect(mocks.resetRequirementCoords).toHaveBeenCalledTimes(1));

    // 通知到达：再丢一次需求坐标缓存（changeTag / 归档态 / 文档模块归属可能是旧值）再重拉，不弹消息
    holder.fn?.({ pluginId: 'com.wharttest.test-cases', reason: 'ai_tool' });
    await waitFor(() => expect(mocks.resetRequirementCoords).toHaveBeenCalledTimes(2));
    expect(casesState.refresh).toHaveBeenCalledTimes(1);
    expect(document.querySelector('.ant-message')).toBeNull();
  });
});

describe('TestCasesPage export filters', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.downloadFile.mockClear();
    casesState.moduleTree = null;
    casesState.moduleFilter = null;
    casesState.selectModule.mockClear();
    casesState.selectRequirements.mockClear();
    casesState.keyword = '登录';
    casesState.priorities = ['P1'];
    casesState.statuses = ['pending'];
    casesState.requirementIds = ['r1'];
  });

  it('exports with the filters the list query uses', async () => {
    mocks.read.mockImplementation(async (action: string) => {
      if (action === 'exports/cases') {
        return { filename: 'cases.xlsx', contentBase64: 'aGVsbG8=' };
      }
      return {};
    });
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    fireEvent.click(screen.getByRole('button', { name: new RegExp(t.exportCases + '$') }));
    await waitFor(() => expect(mocks.read).toHaveBeenCalledWith(
      'exports/cases',
      expect.objectContaining({
        keyword: '登录',
        priorities: ['P1'],
        statuses: ['pending'],
        requirementIds: ['r1'],
        versionName: 'v1.0.0',
      }),
    ));
  });
});

describe('TestCasesPage generate-UI-automation handoff', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.navigateToPlugin.mockClear();
    mocks.uiAutomationAvailable.mockReset().mockResolvedValue(false);
    casesState.selectedIds = new Set<string>();
  });

  const makeCase = (id: string): TestCase => ({
    id,
    code: `TC-${id}`,
    title: `用例 ${id}`,
    module: '',
    priority: 'P1',
    status: 'approved',
    updatedAt: '',
    versionId: 'pv-1',
  });

  it('hands the selected cases to the UI Automation plugin via host.navigate', async () => {
    mocks.uiAutomationAvailable.mockResolvedValue(true);
    casesState.items = [makeCase('c1'), makeCase('c2')];
    casesState.selectedIds = new Set(['c1', 'c2']);
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    // 插件在位才出现入口；点击带参跳转（用例内容不进 URL，对端按 id 反查）。
    const button = await screen.findByRole('button', { name: new RegExp(t.generateUiAuto + '$') });
    fireEvent.click(button);
    await waitFor(() => expect(mocks.navigateToPlugin).toHaveBeenCalledTimes(1));
    expect(mocks.navigateToPlugin).toHaveBeenCalledWith('com.wharttest.ui-automation', {
      source: 'tc',
      caseIds: 'c1,c2',
    });
  });

  it('hides the entry when the UI Automation plugin is unavailable', async () => {
    mocks.uiAutomationAvailable.mockResolvedValue(false);
    casesState.selectedIds = new Set(['c1']);
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByRole('button', { name: new RegExp(t.generateUiAuto + '$') })).toBeNull();
    expect(mocks.navigateToPlugin).not.toHaveBeenCalled();
  });

  it('carries as many ids as the navigate contract allows, never blocks', async () => {
    mocks.uiAutomationAvailable.mockResolvedValue(true);
    // 15 个长 id 拼接必超 200 字符：跳转不被拦，只带契约内前缀并提示其余在对端勾选。
    const ids = Array.from({ length: 15 }, (_, i) => `case-${String(i + 1).padStart(14, '0')}`);
    expect(ids.join(',').length).toBeGreaterThan(200);
    casesState.items = ids.map(makeCase);
    casesState.selectedIds = new Set(ids);
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    const button = await screen.findByRole('button', { name: new RegExp(t.generateUiAuto + '$') });
    fireEvent.click(button);
    await waitFor(() => expect(mocks.navigateToPlugin).toHaveBeenCalledTimes(1));
    const call = mocks.navigateToPlugin.mock.calls[0] as unknown as
      | [string, { source: string; caseIds: string }]
      | undefined;
    const params = call?.[1];
    expect(params?.source).toBe('tc');
    expect((params?.caseIds ?? '').length).toBeLessThanOrEqual(200);
    const carried = (params?.caseIds ?? '').split(',');
    expect(carried.length).toBeGreaterThan(1);
    expect(carried.length).toBeLessThan(15);
    // 前缀保持勾选顺序的前段。
    expect(carried).toEqual(ids.slice(0, carried.length));
  });
});

describe('TestCasesPage Update Cases scope (new + changed points)', () => {
  beforeEach(() => {
    mocks.read.mockReset();
    mocks.fetchRequirementsByIds.mockReset().mockResolvedValue([]);
    mocks.requirementsAvailable.mockReset().mockResolvedValue(true);
    casesState.tree = [];
    aiGenProps.last.mockClear();
  });

  // 页面左树的播种视图：通知标记（change）与需求侧修订标签（changeTag）并存的四类需求点。
  const syncTree: TreeDocNode[] = [
    {
      documentId: 'doc-1',
      documentName: '登录文档',
      modules: [
        {
          moduleId: 'mod-1',
          moduleName: '登录模块',
          requirements: [
            { requirementId: 'r-changed', code: 'REQ-1', title: '变更需求', caseCount: 2, change: 'changed', changeReason: '文档更新至 v2' },
            { requirementId: 'r-modified', code: 'REQ-2', title: '漏通知的修改', caseCount: 1, change: '', changeTag: 'modified' },
            { requirementId: 'r-new', code: 'REQ-3', title: '新增需求点', caseCount: 0, change: '', changeTag: 'new' },
            { requirementId: 'r-plain', code: 'REQ-4', title: '未变动需求', caseCount: 1, change: '' },
          ],
          requirementIds: ['r-changed', 'r-modified', 'r-new', 'r-plain'],
        },
      ],
      requirementIds: ['r-changed', 'r-modified', 'r-new', 'r-plain'],
    },
  ];

  const candidateOf = (id: string, code: string): RequirementCandidate => ({
    id,
    code,
    title: `t-${id}`,
    priority: 'P1',
    moduleName: '登录模块',
    description: 'd',
    documentId: 'doc-1',
    documentName: '登录文档',
    docVersionId: 'dv-1',
    moduleId: 'mod-1',
  });

  it('collects changed and newly added points, tags each row in the confirm scope', async () => {
    casesState.tree = syncTree;
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    const button = await screen.findByRole('button', { name: new RegExp(t.syncChanged + '$') });
    fireEvent.click(button);

    // 三条进范围（变更 / 仅标签的修改 / 新增），未变动的需求不进；新增行带「新增」标签。
    expect(await screen.findByText('变更需求')).toBeTruthy();
    expect(screen.getByText('漏通知的修改')).toBeTruthy();
    expect(screen.getByText('新增需求点')).toBeTruthy();
    expect(screen.queryByText('未变动需求')).toBeNull();
    expect(screen.getByText(t.reqChangeNew)).toBeTruthy();
    expect(screen.getAllByText(t.reqChangeChanged).length).toBe(2);
    // 需求点按「文档 → 模块」层级挂载展示（WHTEST-2415），文档与模块名作为分组行出现。
    expect(screen.getByText('登录文档')).toBeTruthy();
    expect(screen.getByText('登录模块')).toBeTruthy();
    // 新增行没有变更原因，其余两行有（树上的原因 / 兜底原因在确认后才落候选）。
    expect(screen.getByText('文档更新至 v2')).toBeTruthy();
  });

  it('hands the latest content to the AI job: new points carry no fallback change note', async () => {
    casesState.tree = syncTree;
    mocks.fetchRequirementsByIds.mockResolvedValue([
      candidateOf('r-changed', 'REQ-1'),
      candidateOf('r-modified', 'REQ-2'),
      candidateOf('r-new', 'REQ-3'),
    ]);
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    const button = await screen.findByRole('button', { name: new RegExp(t.syncChanged + '$') });
    fireEvent.click(button);
    await screen.findByText('新增需求点');

    const confirmButton = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer .ant-btn-primary',
    );
    expect(confirmButton).toBeTruthy();
    fireEvent.click(confirmButton as HTMLButtonElement);

    await waitFor(() => expect(mocks.fetchRequirementsByIds).toHaveBeenCalledWith(
      ['r-changed', 'r-modified', 'r-new'],
    ));
    // 变更点用树上的原因、漏通知的修改点用兜底原因（变更规则必须触发），新增点不带说明
    // ——没有存量用例可核对，留在生成路径上。
    await waitFor(() => {
      const calls = aiGenProps.last.mock.calls;
      const props = calls[calls.length - 1]?.[0] as
        | { syncRequest?: { candidates: Array<{ id: string; changeReason?: string }> } }
        | undefined;
      expect(props?.syncRequest?.candidates.map((c) => [c.id, c.changeReason])).toEqual([
        ['r-changed', '文档更新至 v2'],
        ['r-modified', t.syncFallbackReason],
        ['r-new', ''],
      ]);
    });
  });

  it('shows the in-flight job state in the confirm scope (same set disables start, other set warns)', async () => {
    // 后台有任务在途时确认框要有状态：在跑的正是这批需求 → 信息条 + 禁用「开始更新」
    //（防顶行）；在跑别的批 → 警告条提示将替换，按钮可用（显式替换意图）。
    casesState.tree = syncTree;
    mocks.prepare.mockImplementation(async () => ({
      job: {
        status: 'running',
        requirements: [{ id: 'r-changed' }, { id: 'r-modified' }, { id: 'r-new' }],
      },
    }));
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    fireEvent.click(await screen.findByRole('button', { name: new RegExp(t.syncChanged + '$') }));
    await screen.findByText('新增需求点');
    await screen.findByText(t.syncBusySame);
    const confirmButton = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer .ant-btn-primary',
    );
    expect(confirmButton?.hasAttribute('disabled')).toBe(true);

    // antd 双字按钮插入空格（「取 消」）：直接按页脚的非主按钮定位关闭。
    const cancelButton = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer .ant-btn:not(.ant-btn-primary)',
    );
    expect(cancelButton).toBeTruthy();
    fireEvent.click(cancelButton as HTMLButtonElement);
    mocks.prepare.mockImplementation(async () => ({
      job: { status: 'running', requirements: [{ id: 'other-1' }] },
    }));
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(t.syncChanged + '$') }));
    await screen.findByText(t.syncBusyReplace);
    const btn2 = document.querySelector<HTMLButtonElement>(
      '.ant-modal .modal-footer .ant-btn-primary',
    );
    expect(btn2?.hasAttribute('disabled')).toBe(false);
  });

  it('reports an empty scope when no requirement point is tagged or marked', async () => {
    casesState.tree = [
      {
        documentId: 'doc-1',
        documentName: '登录文档',
        modules: [
          {
            moduleId: 'mod-1',
            moduleName: '登录模块',
            requirements: [
              { requirementId: 'r-plain', code: 'REQ-4', title: '未变动需求', caseCount: 1, change: '' },
            ],
            requirementIds: ['r-plain'],
          },
        ],
        requirementIds: ['r-plain'],
      },
    ];
    render(<AntdApp><TestCasesPage host={makeHost()} /></AntdApp>);

    const button = await screen.findByRole('button', { name: new RegExp(t.syncChanged + '$') });
    fireEvent.click(button);

    expect(await screen.findByText(t.syncNoChanges)).toBeTruthy();
    expect(mocks.fetchRequirementsByIds).not.toHaveBeenCalled();
  });
});