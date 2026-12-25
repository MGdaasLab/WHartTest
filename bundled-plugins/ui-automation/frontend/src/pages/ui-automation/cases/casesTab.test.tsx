/**
 * 用例列表页签行为测试（mock 宿主桥 + mock useUiApp）：
 * 列表分页 / 筛选 / 勾选批量 / 行操作接线 / 复制删除 / 空态 / 只读禁用 / 左侧目录树与模块下拉。
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
// AppDialog 的通用文案取宿主语言；隔离页测试只关心业务行为，直接提供最小宿主上下文。
vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' as const }),
}));

const state = vi.hoisted(() => ({
  fns: {
    openCaseEditor: vi.fn(),
    closeCaseEditor: vi.fn(),
    openScriptPreview: vi.fn(),
    closeScriptPreview: vi.fn(),
    openRunDetail: vi.fn(),
    closeRunDetail: vi.fn(),
    openStartRunDialog: vi.fn(),
    closeStartRunDialog: vi.fn(),
    showShot: vi.fn(),
    closeShot: vi.fn(),
    switchTab: vi.fn(),
    bumpDataVersion: vi.fn(),
    refreshStatus: vi.fn(async () => undefined),
    afterWrite: vi.fn(async () => undefined),
  },
  hostOverrides: {} as Record<string, unknown>,
}));

vi.mock('../../../app/context', async () => {
  const { getCopy } = await import('../../../i18n');
  const buildHost = () => ({
    ready: true,
    lang: 'zh' as const,
    dark: false,
    t: getCopy('zh'),
    surface: 'page' as const,
    projectId: 'p-1',
    projectName: '演示项目',
    userId: 'u-1',
    userDisplayName: '测试用户',
    versionId: 'pv-1',
    versionName: 'v1.0.0',
    versions: [{ id: 'pv-1', name: 'v1.0.0', status: 'active' }],
    versionNames: { 'pv-1': 'v1.0.0' },
    scopePref: 'current' as const,
    canWrite: true,
    readOnlyReasonKey: '',
    navigation: null,
    slot: null,
    refresh: () => undefined,
    ...state.hostOverrides,
  });
  const buildValue = () => ({
    ...state.fns,
    host: buildHost(),
    status: null,
    setupState: null,
    env: { currentId: 'env-a', envs: [], envId: 'env-a', loaded: true, error: null, missing: null, legacy: [], migrationDismissed: true, selectEnv: () => undefined, reload: async () => undefined, dismissMigration: () => undefined },
    nodes: { items: [], loaded: true, error: null, online: () => [], isOnline: () => false, selectedId: '', remember: () => undefined, reload: async () => undefined, optionLabel: () => '' },
    tab: 'cases' as const,
    dataVersion: 0,
    view: { kind: 'main' } as const,
    startRunDialog: null,
    lightboxArtifactId: null,
  });
  return { useUiApp: () => buildValue() };
});

import { updateScope } from '../../../api';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';
import { formatTime } from '../../../utils';
import type { UiCase } from '../../../types';
import { CasesTab } from './CasesTab';

function caseRow(i: number, overrides: Partial<UiCase> = {}): UiCase {
  return {
    id: `c-${i}`,
    versionId: 'pv-1',
    code: `UIC-${String(i).padStart(4, '0')}`,
    name: `用例 ${i}`,
    module: i % 2 === 1 ? '登录' : '个人中心',
    moduleId: i % 2 === 1 ? 'mod-login' : 'mod-profile',
    priority: i % 3 === 0 ? 'P0' : i % 3 === 1 ? 'P1' : 'P2',
    origin: 'manual',
    description: '',
    tags: [],
    stepCount: i,
    whartUiGoal: '',
    whartUiGoalStale: false,
    createdBy: 'u-1',
    createdAt: '2026-12-15T07:00:00Z',
    updatedAt: '2026-12-15T07:30:00Z',
    latestExec: i % 2 === 1 ? { status: 'passed', runCode: 'RUN-9', runAt: '2026-12-15T07:00:00Z' } : null,
    ...overrides,
  } as UiCase;
}

function makeListHandler(total = 45) {
  const all = Array.from({ length: total }, (_, i) => caseRow(i + 1));
  return (payload: Record<string, unknown>) => {
    const page = Math.max(1, Number(payload.page || 1));
    const pageSize = Math.max(1, Number(payload.pageSize || 20));
    return {
      items: all.slice((page - 1) * pageSize, page * pageSize),
      total: all.length,
      page,
      pageSize,
      allCount: all.length,
      modules: [
        { id: 'mod-login', name: '登录', parentId: '', caseCount: all.filter((c) => c.module === '登录').length },
        { id: 'mod-profile', name: '个人中心', parentId: '', caseCount: all.filter((c) => c.module === '个人中心').length },
      ],
    };
  };
}

const renderTab = (keyword = '') => render(
  <AntdApp>
    <CasesTab keyword={keyword} />
  </AntdApp>,
);

/** 左侧目录树内的查询（树标题与表格文案可能同词，须圈定在侧栏内避免歧义）。 */
const sideText = (label: string) =>
  within(document.querySelector('.ua-cases-side') as HTMLElement).getByText(label);

const sideQuery = (label: string) =>
  within(document.querySelector('.ua-cases-side') as HTMLElement).queryByText(label);

const sideEl = () => document.querySelector('.ua-cases-side') as HTMLElement;
const sideFindBy = (label: string) => within(sideEl()).findByText(label);

/** 侧栏目录树里指定目录行的展开 / 收起箭头（顶级目录默认可见、各自收起）。 */
const sideSwitcherOf = (label: string): HTMLElement =>
  sideText(label).closest('.ant-tree-treenode')?.querySelector('.ant-tree-switcher') as HTMLElement;

/** 新建模块弹窗「上级模块」下拉树里标题等于 text 的目录行。 */
const parentTreeNode = (text: string): HTMLElement | undefined =>
  (Array.from(document.querySelectorAll('.ant-select-tree-treenode')) as HTMLElement[]).find(
    (node) => node.querySelector('.ant-select-tree-title')?.textContent?.trim() === text,
  );

/** 侧栏目录树根节点的加号：打开新建模块弹窗。 */
async function openModuleCreate() {
  fireEvent.click(await screen.findByRole('button', { name: '新建模块' }));
}

async function locateRowAction(row: HTMLElement, name: string) {
  const inline = within(row).queryByRole('button', { name });
  if (inline) return inline;
  fireEvent.click(within(row).getByRole('button', { name: '更多操作' }));
  return screen.findByRole('menuitem', { name });
}

async function chooseRowAction(row: HTMLElement, name: string) {
  fireEvent.click(await locateRowAction(row, name));
}

function actionDisabled(el: HTMLElement): boolean {
  return (el as HTMLButtonElement).disabled === true || el.getAttribute('aria-disabled') === 'true';
}

const payloadsOf = (action: string): Record<string, unknown>[] =>
  fixture.invoke.mock.calls
    .filter((call: unknown[]) => call[0] === action)
    .map((call: unknown[]) => call[2] as Record<string, unknown>);

const lastPayload = (action: string): Record<string, unknown> | undefined => {
  const list = payloadsOf(action);
  return list[list.length - 1];
};

let fixture: BridgeFixture;
/** 壳层搜索绑定桩（t-1267）：断言工具条搜索框的输入回传。 */
const onSearch = vi.fn();

/** 每条用例独立的模块序号：树展开集合经 prefs 缓存在模块级内存里（按项目 id 分桶），换 id 隔离。 */
let scopeSeq = 0;

describe('CasesTab (case list)', () => {
  beforeEach(() => {
    removeBridge();
    onSearch.mockClear();
    state.hostOverrides = {};
    for (const fn of Object.values(state.fns)) (fn as ReturnType<typeof vi.fn>).mockClear();
    scopeSeq += 1;
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'current', projectId: `p-cases-tab-${scopeSeq}`, canWrite: true, readOnlyReasonKey: '' });
    fixture = installBridge({ handlers: {} });
    fixture.handlers['cases/list'] = makeListHandler(45);
  });

  afterEach(() => {
    removeBridge();
  });

  it('渲染列表行、分页条常显与左侧目录树（只渲染插件自己的目录，不镜像测试用例侧的需求树）', async () => {
    renderTab();
    expect(await screen.findByText('UIC-0001')).toBeTruthy();
    await waitFor(() => expect(document.querySelectorAll('.ant-table-tbody tr.ant-table-row').length).toBe(20));
    expect(screen.getByText('共 45 条')).toBeTruthy();
    // 目录树：根节点「全部用例」与顶级目录平级，首屏就能看到目录（各自收起）；没有需求
    // 文档 / 需求点 / 收纳组。
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    expect(sideText('登录')).toBeTruthy();
    expect(sideText('个人中心')).toBeTruthy();
    expect(sideQuery('登录需求文档')).toBeNull();
    expect(sideQuery('未关联需求模块')).toBeNull();
    const execPill = screen.getAllByTitle(`最近执行：RUN-9 · ${formatTime('2026-12-15T07:00:00Z')}`)[0];
    expect(execPill.textContent).toBe('通过');
  });

  it('执行结果为空显示 —：没跑过的用例不返回 null 占位', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    // UIC-0002 fixture latestExec: null，执行结果列应显示 — 而非空。
    const row = screen.getByText('UIC-0002').closest('tr') as HTMLElement;
    expect(within(row).getAllByText('—').length).toBeGreaterThan(0);
  });

  it('版本列恒显示（t-1329）：当前版本范围显示所选版本名；回退链 versionId → 宿主版本映射', async () => {
    // 当前版本范围（fixture 默认 scope 'current' + versionId）：列恒在，行显示映射版本名。
    renderTab();
    await screen.findByText('UIC-0001');
    expect(screen.getAllByText('项目版本').length).toBeGreaterThan(0);
    // versionId 'pv-1' 经宿主 versions 映射为 'v1.0.0'。
    expect(screen.getAllByText('v1.0.0').length).toBeGreaterThan(0);
    // 全部版本范围同样恒显示。
    cleanup();
    state.hostOverrides = { scopePref: 'all', versionId: '' };
    renderTab();
    await screen.findByText('UIC-0001');
    expect(screen.getAllByText('项目版本').length).toBeGreaterThan(0);
    // 未知的 versionId 回退显示原始 id；无 versionId 显示 '—'。
    cleanup();
    state.hostOverrides = { scopePref: 'all', versionId: '' };
    fixture.handlers['cases/list'] = () => ({
      items: [
        caseRow(1, { versionId: 'pv-unknown' }),
        caseRow(2, { versionId: '' }),
      ],
      total: 2, page: 1, pageSize: 20, allCount: 2, modules: [],
    });
    renderTab();
    await screen.findByText('UIC-0001');
    expect(screen.getByText('pv-unknown')).toBeTruthy();
    expect(screen.getAllByText('—').length).toBeGreaterThan(0);
  });

  it('列表按版本范围取数（口径撕裂回归）：全部版本发 allVersions=1、钉版本发 projectVersionId，主列表走 GET 读口', async () => {
    // 全部版本：read 口下发 allVersions=1、不带 projectVersionId——列表与徽标 / 目录树同一口径
    // （此前主列表误走 write()，被无条件注入的 projectVersionId 错钉成单版本，出现「徽标 9 条、列表 0 条」）。
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'all', projectId: `p-cases-scope-${scopeSeq}`, canWrite: true, readOnlyReasonKey: '' });
    renderTab();
    await screen.findByText('UIC-0001');
    const allCalls = fixture.invoke.mock.calls.filter((call: unknown[]) => call[0] === 'cases/list');
    expect(allCalls.length).toBeGreaterThan(0);
    expect(allCalls.every((call: unknown[]) => call[1] === 'GET')).toBe(true);
    expect(lastPayload('cases/list')).toMatchObject({ allVersions: '1' });
    expect('projectVersionId' in (lastPayload('cases/list') as Record<string, unknown>)).toBe(false);
    // 钉版本：发 projectVersionId，不带 allVersions。
    cleanup();
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'current', projectId: `p-cases-scope-${scopeSeq}-b`, canWrite: true, readOnlyReasonKey: '' });
    renderTab();
    await screen.findByText('UIC-0001');
    expect(lastPayload('cases/list')).toMatchObject({ projectVersionId: 'pv-1' });
    expect('allVersions' in (lastPayload('cases/list') as Record<string, unknown>)).toBe(false);
  });

  it('工具条搜索框（t-1267）：壳层绑定的搜索框在「全部优先级」下拉左侧，输入回传壳层', async () => {
    render(
      <AntdApp>
        <CasesTab
          keyword=""
          search={{ value: '', placeholder: '搜索用例编号或名称…', ariaLabel: '搜索用例编号或名称…', onChange: (value: string) => onSearch(value) }}
        />
      </AntdApp>,
    );
    await screen.findByText('UIC-0001');
    const toolbar = document.querySelector('.ua-cases-toolbar') as HTMLElement;
    const searchWrap = toolbar.querySelector('.app-search') as HTMLElement;
    const prio = toolbar.querySelector('.ua-cases-prio') as HTMLElement;
    expect(searchWrap).toBeTruthy();
    expect(prio).toBeTruthy();
    // 参照 test-cases 工具条顺序：搜索框在优先级下拉左侧。
    expect(searchWrap.compareDocumentPosition(prio) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // 输入回传壳层绑定（不落页签状态）。
    // type="search" 的输入框 ARIA role 是 searchbox（AntDesign §2.2）。
    const input = within(searchWrap).getByRole('searchbox') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '登录' } });
    expect(onSearch).toHaveBeenLastCalledWith('登录');
  });

  it('树结构：根节点无计数徽标，加号按钮常驻根节点行（canWrite）', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    // 根节点照抄 tc-tree-all-title：无计数徽标，是叶子（没有展开箭头）；目录的新增入口
    // （加号）在根节点行上。
    const rootNode = sideText('全部用例').closest('.ant-tree-treenode') as HTMLElement;
    const rootRow = rootNode.querySelector('.ua-cases-mod') as HTMLElement;
    expect(rootRow.querySelector('.ua-cases-mod-count')).toBeNull();
    expect(rootNode.querySelector('.ant-tree-switcher-noop')).toBeTruthy();
    expect(within(rootRow).getByRole('button', { name: '新建模块' })).toBeTruthy();
    // 目录行不带计数徽标（顶级目录默认可见，无需展开）。
    const dirRow = sideText('登录').closest('.ua-cases-mod') as HTMLElement;
    expect(dirRow.querySelector('.ua-cases-mod-count')).toBeNull();
    expect(document.querySelectorAll('.ua-cases-mod-count').length).toBe(0);
  });

  it('树随列表刷新同步：删除用例后重取 cases/list，根节点加号仍在', async () => {
    const pool = [caseRow(1, { module: '登录' }), caseRow(2, { module: '登录' }), caseRow(3, { module: '', moduleId: '' })];
    fixture.handlers['cases/list'] = () => ({
      items: pool,
      total: pool.length,
      page: 1,
      pageSize: 20,
      allCount: pool.length,
      modules: [{ id: 'mod-login', name: '登录', parentId: '', caseCount: pool.filter((c) => c.module === '登录').length }],
    });
    fixture.handlers['cases/delete'] = (payload: Record<string, unknown>) => {
      const at = pool.findIndex((c) => c.id === payload.id);
      if (at >= 0) pool.splice(at, 1);
      return { removedFromSuites: 0 };
    };
    renderTab();
    await screen.findByText('UIC-0001');
    // 删除一条用例 → load() 重取 cases/list → 列表与树数据同步刷新（根节点加号常驻不失效）。
    const row = (await screen.findByText('UIC-0001')).closest('tr') as HTMLElement;
    await chooseRowAction(row, '删除');
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已删除')).toBeTruthy();
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    const rootRow = sideText('全部用例').closest('.ua-cases-mod') as HTMLElement;
    expect(within(rootRow).getByRole('button', { name: '新建模块' })).toBeTruthy();
  });

  it('keyword 变化重置页码并带词重查；换页保留筛选', async () => {
    const view = renderTab();
    await screen.findByText('UIC-0001');
    view.rerender(
      <AntdApp>
        <CasesTab keyword="登录" />
      </AntdApp>,
    );
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ keyword: '登录', page: 1 }));
    fireEvent.click((document.querySelector('.ant-pagination-next') as HTMLElement).querySelector('button') as Element);
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ keyword: '登录', page: 2 }));
    fireEvent.click((document.querySelector('.ant-pagination-next') as HTMLElement).querySelector('button') as Element);
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ keyword: '登录', page: 3 }));
  });

  it('优先级筛选回第一页', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    fireEvent.mouseDown(document.querySelector('.ua-cases-prio') as Element);
    // antd v6：role=option 是隐藏的 ARIA 镜像，可交互选项是 .ant-select-item-option[title]
    fireEvent.click(await screen.findByTitle('P0'));
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ priority: 'P0', page: 1 }));
  });

  it('表头全选勾当前页 20 条，批量条出现并可批量运行 / 批量脚本 / 删除；行复选框可单独增减', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    fireEvent.click(document.querySelector('.ant-table-thead .ant-checkbox-input') as HTMLInputElement);
    expect(await screen.findByText('已选 20 条')).toBeTruthy();
    fireEvent.click(within(screen.getByText('已选 20 条').closest('.ua-cases-batch') as HTMLElement).getByRole('button', { name: /运行选中/ }));
    expect(state.fns.openStartRunDialog).toHaveBeenCalledTimes(1);
    const batchRunArg = (state.fns.openStartRunDialog as ReturnType<typeof vi.fn>).mock.calls[0][0] as { caseIds: string[] };
    expect(batchRunArg.caseIds).toHaveLength(20);
    expect(batchRunArg.caseIds).toContain('c-1');
    fireEvent.click(within(screen.getByText('已选 20 条').closest('.ua-cases-batch') as HTMLElement).getByRole('button', { name: /脚本/ }));
    const batchScriptArg = (state.fns.openScriptPreview as ReturnType<typeof vi.fn>).mock.calls[0][0] as { caseIds: string[] };
    expect(batchScriptArg.caseIds).toHaveLength(20);
    // 批量删除按钮在批量条内（t-1284）：点击弹确认框（带数量）。
    fireEvent.click(within(screen.getByText('已选 20 条').closest('.ua-cases-batch') as HTMLElement).getByRole('button', { name: /删除选中/ }));
    expect(await screen.findByText('将删除选中的 20 条用例，删除后不可恢复。')).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /取\s*消/ }));
    // 取消不删（AppDialog 关闭动画期间节点仍在 DOM，不按 DOM 消失断言）。
    expect(payloadsOf('cases/delete')).toHaveLength(0);
    const rowChk = document.querySelectorAll('.ant-table-tbody tr.ant-table-row .ant-checkbox-input')[0] as HTMLInputElement;
    fireEvent.click(rowChk);
    expect(await screen.findByText('已选 19 条')).toBeTruthy();
  });

  it('批量删除（t-1284）：确认后逐条 cases/delete、清空勾选并刷新列表；失败条数统一提示', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    // 勾两条：一条正常删、一条已被他人删除（not_found 按成功容错）；另造一条失败由 handler 抛错。
    const deleteCalls: Record<string, unknown>[] = [];
    fixture.handlers['cases/delete'] = (payload: Record<string, unknown>) => {
      deleteCalls.push(payload);
      if (payload.id === 'c-3') throw Object.assign(new Error('gone'), { code: 'boom' });
      if (payload.id === 'c-2') throw Object.assign(new Error('nf'), { code: 'not_found' });
      return { removedFromSuites: 0 };
    };
    const rowChecks = document.querySelectorAll('.ant-table-tbody tr.ant-table-row .ant-checkbox-input');
    fireEvent.click(rowChecks[0] as HTMLInputElement);
    fireEvent.click(rowChecks[1] as HTMLInputElement);
    fireEvent.click(rowChecks[2] as HTMLInputElement);
    expect(await screen.findByText('已选 3 条')).toBeTruthy();
    fireEvent.click(within(screen.getByText('已选 3 条').closest('.ua-cases-batch') as HTMLElement).getByRole('button', { name: /删除选中/ }));
    expect(await screen.findByText('将删除选中的 3 条用例，删除后不可恢复。')).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    // not_found（已删除 / 不存在）按成功容错计入删除数；真失败单独提示（参照 RunsTab 同款）。
    expect(await screen.findByText('已删除 2 条用例')).toBeTruthy();
    expect(screen.getByText('1 条删除失败')).toBeTruthy();
    // 快照按勾选顺序逐条删除；结束清空勾选（批量条消失）并重取列表。
    expect(deleteCalls.map((p) => p.id)).toEqual(['c-1', 'c-2', 'c-3']);
    await waitFor(() => expect(screen.queryByText(/已选 \d+ 条/)).toBeNull());
  });

  it('行操作接线：运行 / 脚本 / 编辑；名称不触发编辑', async () => {
    renderTab();
    const row = (await screen.findByText('UIC-0001')).closest('tr') as HTMLElement;
    await chooseRowAction(row, '运行');
    expect(state.fns.openStartRunDialog).toHaveBeenCalledWith({ caseIds: ['c-1'] });
    await chooseRowAction(row, '脚本');
    expect(state.fns.openScriptPreview).toHaveBeenCalledWith({ caseIds: ['c-1'] });
    await chooseRowAction(row, '编辑');
    expect(state.fns.openCaseEditor).toHaveBeenCalledWith('c-1');
    fireEvent.click(within(row).getByText('用例 1'));
    expect(state.fns.openCaseEditor).toHaveBeenCalledTimes(1);
  });

  it('复制：cases/duplicate 后 toast 已保存并刷新 + afterWrite(status)', async () => {
    fixture.handlers['cases/duplicate'] = () => ({ item: caseRow(99) });
    renderTab();
    const row = (await screen.findByText('UIC-0001')).closest('tr') as HTMLElement;
    await chooseRowAction(row, '复制');
    expect(await screen.findByText('已保存')).toBeTruthy();
    await waitFor(() => expect(lastPayload('cases/duplicate')).toMatchObject({ id: 'c-1' }));
    await waitFor(() => expect(state.fns.afterWrite).toHaveBeenCalledWith('status'));
  });

  it('删除：确认框 → cases/delete → toast 已删除 → 列表刷新 + afterWrite(status)', async () => {
    fixture.handlers['cases/delete'] = () => ({ removedFromSuites: 0 });
    renderTab();
    const row = (await screen.findByText('UIC-0001')).closest('tr') as HTMLElement;
    await chooseRowAction(row, '删除');
    expect(await screen.findByText('确定删除 UI 用例「用例 1」？若被套件引用也会一并移除。')).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已删除')).toBeTruthy();
    await waitFor(() => expect(lastPayload('cases/delete')).toMatchObject({ id: 'c-1' }));
    await waitFor(() => expect(state.fns.afterWrite).toHaveBeenCalledWith('status'));
  });

  it('删除末页最后一条后回退到第一页（末页回退）', async () => {
    const pool = Array.from({ length: 21 }, (_, i) => caseRow(i + 1));
    fixture.handlers['cases/list'] = (payload: Record<string, unknown>) => {
      const page = Math.max(1, Number(payload.page || 1));
      return { items: pool.slice((page - 1) * 20, page * 20), total: pool.length, page, pageSize: 20, modules: [] };
    };
    fixture.handlers['cases/delete'] = (payload: Record<string, unknown>) => {
      const at = pool.findIndex((c) => c.id === payload.id);
      if (at >= 0) pool.splice(at, 1);
      return { removedFromSuites: 0 };
    };
    renderTab();
    await screen.findByText('UIC-0001');
    fireEvent.click((document.querySelector('.ant-pagination-next') as HTMLElement).querySelector('button') as Element);
    const row = (await screen.findByText('UIC-0021')).closest('tr') as HTMLElement;
    await chooseRowAction(row, '删除');
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('共 20 条')).toBeTruthy();
  });

  it('空态（非过滤）：给 AI 生成与新建用例；新建进 openCaseEditor(null)，AI 打开弹窗', async () => {
    fixture.handlers['cases/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 20, modules: [] });
    renderTab();
    expect(await screen.findByText('当前版本还没有 UI 自动化用例')).toBeTruthy();
    expect(screen.getByText('可以手工编写可视化步骤，或使用 AI 按自然语言目标 / 已有用例一键生成。')).toBeTruthy();
    fireEvent.click(screen.getAllByRole('button', { name: /新建用例/ })[0]);
    expect(state.fns.openCaseEditor).toHaveBeenCalledWith(null);
    fireEvent.click(screen.getAllByRole('button', { name: /AI 生成用例/ })[0]);
    expect(await screen.findByText('AI 生成 UI 自动化用例')).toBeTruthy();
  });

  it('空态（过滤态）：标题切换且提供清空筛选', async () => {
    fixture.handlers['cases/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 20, modules: [] });
    const view = renderTab('zzz');
    expect(await screen.findByText('没有符合筛选条件的记录')).toBeTruthy();
    expect(screen.queryByText('可以手工编写可视化步骤，或使用 AI 按自然语言目标 / 已有用例一键生成。')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '清空筛选' }));
    await waitFor(() => {
      const last = lastPayload('cases/list') as Record<string, unknown> | undefined;
      expect(last?.moduleId ?? '').toBe('');
      expect(last?.priority ?? '').toBe('');
    });
    view.rerender(
      <AntdApp>
        <CasesTab keyword="zzz" />
      </AntdApp>,
    );
  });

  it('只读（canWrite=false）：运行 / 复制 / 删除 / 新建 / AI 禁用，脚本与编辑仍可用', async () => {
    state.hostOverrides = { canWrite: false };
    renderTab();
    const row = (await screen.findByText('UIC-0001')).closest('tr') as HTMLElement;
    expect(actionDisabled(await locateRowAction(row, '运行'))).toBe(true);
    expect(actionDisabled(await locateRowAction(row, '复制'))).toBe(true);
    expect(actionDisabled(await locateRowAction(row, '删除'))).toBe(true);
    expect(actionDisabled(await locateRowAction(row, '脚本'))).not.toBe(true);
    expect(actionDisabled(await locateRowAction(row, '编辑'))).not.toBe(true);
    expect((screen.getByRole('button', { name: /新建用例/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getAllByRole('button', { name: /AI 生成用例/ })[0] as HTMLButtonElement).disabled).toBe(true);
  });

  it('存在进行中的 casegen_job 时：占位消失即自动刷新用例列表与顶部计数', async () => {
    let jobAlive = true;
    let currentCases: UiCase[] = [];
    fixture.handlers['cases/list'] = () => ({
      items: currentCases,
      total: currentCases.length,
      page: 1,
      pageSize: 20,
      modules: currentCases
        .filter((c) => c.module)
        .map((c, i) => ({ id: 'mod-' + i, name: c.module, caseCount: 1 })),
    });
    fixture.handlers['ai/page-runs'] = () => ({
      runs: jobAlive
        ? [{ kind: 'casegen_job', runKey: 'rk-login', status: 'running', progress: null, startedAt: '', updatedAt: '' }]
        : [],
    });

    renderTab();
    expect(await screen.findByText('当前版本还没有 UI 自动化用例')).toBeTruthy();

    // 模拟对话侧工具生成完毕并删掉 casegen_job 占位；触发 focus 立即探测（无需等待 3 秒）。
    jobAlive = false;
    currentCases = [caseRow(11, { code: 'UIC-0011', name: '账号密码登录成功并跳转首页' })];
    window.dispatchEvent(new Event('focus'));

    expect(await screen.findByText('UIC-0011')).toBeTruthy();
    expect(screen.getByText('账号密码登录成功并跳转首页')).toBeTruthy();
    expect(state.fns.afterWrite).toHaveBeenCalledWith('status');
  });

  it('模块实体：新建模块 → modules/create → toast 已保存并刷新', async () => {
    fixture.handlers['modules/create'] = (payload: Record<string, unknown>) => ({
      item: { id: 'mod-new', name: payload.name, caseCount: 0 },
    });
    renderTab();
    await screen.findByText('UIC-0001');
    // 新建模块入口收敛到左侧目录树根节点「全部用例」的加号。
    await openModuleCreate();
    fireEvent.change(await screen.findByTestId('module-name-input'), { target: { value: '订单模块' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已保存')).toBeTruthy();
    await waitFor(() => expect(lastPayload('modules/create')).toMatchObject({ name: '订单模块' }));
  });

  it('模块实体：空名称提交被拦截，不发 modules/create', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    await openModuleCreate();
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('请输入模块名称')).toBeTruthy();
    expect(payloadsOf('modules/create')).toHaveLength(0);
  });

  it('模块实体：弹窗重开不残留上次输入（WHTEST-2433）', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    // 输入名称后取消关闭；moduleForm 是页面级 useForm 实例，store 不随弹窗卸载清空，
    // 再打开时名称框必须为空（由打开时 resetFields + setFieldsValue 保证）。
    await openModuleCreate();
    fireEvent.change(await screen.findByTestId('module-name-input'), { target: { value: '订单模块' } });
    fireEvent.click(await screen.findByRole('button', { name: /取\s*消/ }));
    await waitFor(() => expect(screen.queryByTestId('module-name-input')).toBeNull());
    await openModuleCreate();
    expect((await screen.findByTestId('module-name-input') as HTMLInputElement).value).toBe('');
  });

  it('目录树：顶级目录默认可见、点目录行按 moduleId 筛选、点根节点清空筛选、展开集合记入偏好', async () => {
    fixture.handlers['cases/list'] = () => ({
      items: [], total: 0, page: 1, pageSize: 20, allCount: 0,
      modules: [
        { id: 'mod-login', name: '登录', parentId: '', caseCount: 0 },
        { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 0 },
        { id: 'sub', name: '子目录', parentId: 'v10', caseCount: 0 },
      ],
    });
    renderTab();
    await waitFor(() => expect(sideText('登录')).toBeTruthy());
    // 顶级目录与根节点平级，默认可见（各自收起）；测试用例侧的需求文档 / 需求点不再上树。
    expect(sideQuery('登录需求文档')).toBeNull();
    expect(sideQuery('子目录')).toBeNull();
    // 展开集合写入偏好（caseTreeExpanded），刷新后保持。
    fireEvent.click(sideSwitcherOf('V1.0 需求'));
    await waitFor(() => {
      const putCall = [...fixture.rpc.mock.calls].reverse().find((c) => c[0] === 'plugin.store.put');
      const saved = (putCall?.[1] as { value?: { caseTreeExpanded?: string[] } })?.value;
      expect(saved?.caseTreeExpanded).toContain('mod:v10');
    });
    const dirNode = (await sideFindBy('子目录')).closest('.ant-tree-treenode') as HTMLElement;
    // 点目录行：cases/list 带 moduleId（后端按目录 id 展开「节点 + 全部子孙」），不再带需求筛选。
    fireEvent.click(sideText('子目录'));
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ moduleId: 'sub' }));
    expect('requirementIds' in (lastPayload('cases/list') as Record<string, unknown>)).toBe(false);
    await waitFor(() => expect(dirNode.className).toContain('ant-tree-treenode-selected'));
    // 点根节点「全部用例」：清空目录筛选，高亮回根（read 口空串参数被剥掉 = 键缺失，worker 同义无筛选）。
    fireEvent.click(sideText('全部用例'));
    await waitFor(() => expect('moduleId' in (lastPayload('cases/list') as Record<string, unknown>)).toBe(false));
    await waitFor(() =>
      expect(sideText('全部用例').closest('.ant-tree-treenode')?.className).toContain('ant-tree-treenode-selected'),
    );
  });

  it('目录树展开状态在刷新后保持：挂载时读回偏好记忆的展开集合', async () => {
    // 换项目 id：prefs 按项目缓存水合（storageKey = run.<projectId>），强制经本用例的
    // store.get 桩重新读回。
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'current', projectId: 'p-restore-dir', canWrite: true, readOnlyReasonKey: '' });
    fixture.handlers['cases/list'] = () => ({
      items: [], total: 0, page: 1, pageSize: 20, allCount: 0,
      modules: [
        { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 0 },
        { id: 'sub', name: '子目录', parentId: 'v10', caseCount: 0 },
      ],
    });
    fixture.rpcHandlers['plugin.store.get'] = () => ({
      found: true,
      value: { caseTreeExpanded: ['mod:v10'] },
    });
    renderTab();
    await waitFor(() => expect(sideText('V1.0 需求')).toBeTruthy());
    // 展开集合已恢复：上次展开过的目录，其子目录挂载读回后直接渲染（用户无需重新展开）。
    await waitFor(() => expect(sideText('子目录')).toBeTruthy());
  });

  it('列表「模块」列显示所属目录的完整路径（不同上级下的同名模块靠路径区分）', async () => {
    fixture.handlers['cases/list'] = () => ({
      items: [
        caseRow(1, { module: '登录', moduleId: 'l1' }),
        caseRow(2, { module: '登录', moduleId: 'l2' }),
        caseRow(3, { module: '', moduleId: '' }),
        caseRow(4, { module: '散落目录', moduleId: 'gone' }),
      ],
      total: 4, page: 1, pageSize: 20, allCount: 4,
      modules: [
        { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 1 },
        { id: 'l1', name: '登录', parentId: 'v10', caseCount: 1 },
        { id: 'v11', name: 'V1.1 需求', parentId: '', caseCount: 1 },
        { id: 'l2', name: '登录', parentId: 'v11', caseCount: 1 },
      ],
    });
    renderTab();
    await screen.findByText('UIC-0001');
    // 行选择勾选框占第 0 列，其后依次是编号 / 名称 / 模块。
    const moduleCell = (code: string): string | null | undefined => {
      const row = screen.getByText(code).closest('tr') as HTMLElement;
      return row.querySelectorAll('td')[3]?.textContent;
    };
    expect(moduleCell('UIC-0001')).toBe('V1.0 需求 / 登录');
    expect(moduleCell('UIC-0002')).toBe('V1.1 需求 / 登录');
    // 未分组显示 —；归属目录已不在目录清单里时回落末级名文本。
    expect(moduleCell('UIC-0003')).toBe('—');
    expect(moduleCell('UIC-0004')).toBe('散落目录');
  });

  it('需求目录只服务 AI 导入清单：requirements.list@1 仍拉取，但不再随 cases/list 下发、不上左侧树', async () => {
    fixture = installBridge({
      handlers: {},
      pluginCallHandlers: {
        'com.wharttest.requirements|requirements.list@1': () => ({
          items: [
            { id: 'req-e1', code: 'REQ-001', title: '登录成功', documentId: 'doc-e', documentName: '电商需求', moduleId: 'mod-e1', moduleName: '账户' },
          ],
          total: 1,
        }),
      },
    });
    fixture.handlers['cases/list'] = makeListHandler(0);
    renderTab();
    expect(await screen.findByText('当前版本还没有 UI 自动化用例')).toBeTruthy();
    // 目录仍经互操作网关拉取（AI 生成弹窗的导入清单用）。
    await waitFor(() => expect(fixture.pluginCall).toHaveBeenCalled());
    // 左侧树是插件自己的目录树：空项目只有根节点，需求插件的文档 / 模块不上树。
    expect(sideQuery('电商需求')).toBeNull();
    expect(sideQuery('账户')).toBeNull();
    const payload = lastPayload('cases/list') as Record<string, unknown>;
    expect('withTree' in payload).toBe(false);
    expect('requirements' in payload).toBe(false);
  });

  it('模块实体：新建可选上级模块（上级是目录树下拉，选中后显示完整路径；parentId 随弹窗选择下发）', async () => {
    fixture.handlers['cases/list'] = () => ({
      items: [], total: 0, page: 1, pageSize: 20, allCount: 0,
      modules: [
        { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 0 },
        { id: 'mod-a', name: '登录', parentId: 'v10', caseCount: 0 },
      ],
    });
    fixture.handlers['modules/create'] = (payload: Record<string, unknown>) => ({
      item: { id: 'mod-new', name: payload.name, parentId: payload.parentId, caseCount: 0 },
    });
    renderTab();
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    await openModuleCreate();
    fireEvent.change(await screen.findByTestId('module-name-input'), { target: { value: '子模块' } });
    // 上级目录下拉是树形：父目录默认收起，先展开再点子目录行。
    fireEvent.mouseDown(document.querySelector('.ua-cases-mod-parent .ant-select') as Element);
    await waitFor(() => expect(parentTreeNode('V1.0 需求')).toBeTruthy());
    fireEvent.click(parentTreeNode('V1.0 需求')?.querySelector('.ant-select-tree-switcher') as Element);
    await waitFor(() => expect(parentTreeNode('登录')).toBeTruthy());
    fireEvent.click(parentTreeNode('登录')?.querySelector('.ant-select-tree-node-content-wrapper') as Element);
    // 选中后下拉框显示完整路径。
    await waitFor(() =>
      expect(document.querySelector('.ua-cases-mod-parent')?.textContent).toContain('V1.0 需求 / 登录'),
    );
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已保存')).toBeTruthy();
    await waitFor(() => expect(lastPayload('modules/create')).toMatchObject({ name: '子模块', parentId: 'mod-a' }));
  });

  it('目录闭环：根节点加号新建模块后目录行立即可见，点行按 moduleId 筛选，点根节点回到全部用例', async () => {
    const moduleRows = [
      { id: 'mod-login', name: '登录', parentId: '', caseCount: 23 },
      { id: 'mod-profile', name: '个人中心', parentId: '', caseCount: 22 },
    ];
    const listPayloads: Record<string, unknown>[] = [];
    fixture.handlers['cases/list'] = (payload: Record<string, unknown>) => {
      listPayloads.push({ ...payload });
      return { ...makeListHandler(45)(payload), modules: moduleRows.map((m) => ({ ...m })) };
    };
    fixture.handlers['modules/create'] = (payload: Record<string, unknown>) => {
      const item = { id: 'mod-new', name: String(payload.name || ''), parentId: String(payload.parentId || ''), caseCount: 0 };
      moduleRows.push(item);
      return { item };
    };
    renderTab();
    await screen.findByText('UIC-0001');
    // 主诉（WHTEST-2236）：新建模块后目录行立即可见——顶级目录与根节点平级，保存后 load
    // 重取 cases/list 就能看到新目录，不用再展开任何节点。
    await openModuleCreate();
    fireEvent.change(await screen.findByTestId('module-name-input'), { target: { value: '冒烟模块' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已保存')).toBeTruthy();
    expect(await sideFindBy('冒烟模块')).toBeTruthy();
    expect(sideText('登录')).toBeTruthy();
    // 点既有目录行：moduleId 子树筛选。
    fireEvent.click(sideText('登录'));
    await waitFor(() => expect(listPayloads[listPayloads.length - 1]).toMatchObject({ moduleId: 'mod-login' }));
    // 点根节点：清空目录筛选（read 口空串参数被剥掉 = 键缺失，worker 同义无筛选）。
    fireEvent.click(sideText('全部用例'));
    await waitFor(() => expect('moduleId' in (listPayloads[listPayloads.length - 1] as Record<string, unknown>)).toBe(false));
  });

  it('目录行菜单接线（t-2236）：重命名 → modules/rename；删除 → 确认 → modules/delete', async () => {
    const moduleRows = [{ id: 'mod-a', name: '登录', parentId: '', caseCount: 2 }];
    fixture.handlers['cases/list'] = () => ({
      items: [], total: 0, page: 1, pageSize: 20, allCount: 0,
      modules: moduleRows.map((m) => ({ ...m })),
    });
    fixture.handlers['modules/rename'] = (payload: Record<string, unknown>) => {
      const row = moduleRows.find((m) => m.id === payload.id);
      if (!row) throw Object.assign(new Error('gone'), { code: 'not_found' });
      row.name = String(payload.name || '');
      return { item: { ...row }, movedCases: 0 };
    };
    fixture.handlers['modules/delete'] = (payload: Record<string, unknown>) => {
      const at = moduleRows.findIndex((m) => m.id === payload.id);
      if (at >= 0) moduleRows.splice(at, 1);
      return { movedCases: 2, movedSubmodules: 0 };
    };
    renderTab();
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    const row = (await sideFindBy('登录')).closest('.ant-tree-treenode') as HTMLElement;
    const more = within(row).getByRole('button', { name: '更多操作: 登录' });
    // 重命名：菜单 → 弹窗带原名 → 改名提交 → modules/rename {id, name}；树随刷新改名。
    fireEvent.click(more);
    fireEvent.click(await screen.findByRole('menuitem', { name: '重命名模块' }));
    const input = await screen.findByTestId('module-name-input') as HTMLInputElement;
    expect(input.value).toBe('登录');
    fireEvent.change(input, { target: { value: '登录回归' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已保存')).toBeTruthy();
    await waitFor(() => expect(lastPayload('modules/rename')).toMatchObject({ id: 'mod-a', name: '登录回归' }));
    await sideFindBy('登录回归');
    // 删除：菜单 → 确认框（带受影响用例数）→ modules/delete；刷新后目录行消失。
    const renamedRow = await sideFindBy('登录回归');
    fireEvent.click(within(renamedRow.closest('.ant-tree-treenode') as HTMLElement).getByRole('button', { name: '更多操作: 登录回归' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '删除模块' }));
    // 与表格删除共用 ConfirmDialog：标题、确认/取消与破坏色同一口径。
    expect(await screen.findByText('确认删除')).toBeTruthy();
    expect(await screen.findByText(/其下 2 条用例将挪回未分组/)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已删除')).toBeTruthy();
    await waitFor(() => expect(lastPayload('modules/delete')).toMatchObject({ id: 'mod-a' }));
    await waitFor(() => expect(sideQuery('登录回归')).toBeNull());
  });

  it('新建子模块（t-2236）：目录行菜单打开弹窗并预选上级模块，modules/create 带该 parentId，上级自动展开', async () => {
    const moduleRows = [{ id: 'mod-a', name: '登录', parentId: '', caseCount: 0 }];
    fixture.handlers['cases/list'] = () => ({
      items: [], total: 0, page: 1, pageSize: 20, allCount: 0,
      modules: moduleRows.map((m) => ({ ...m })),
    });
    fixture.handlers['modules/create'] = (payload: Record<string, unknown>) => {
      const item = { id: 'mod-new', name: String(payload.name || ''), parentId: String(payload.parentId || ''), caseCount: 0 };
      moduleRows.push(item);
      return { item };
    };
    renderTab();
    await waitFor(() => expect(sideText('全部用例')).toBeTruthy());
    // 上级目录默认收着。
    expect(sideQuery('回归')).toBeNull();
    const row = (await sideFindBy('登录')).closest('.ant-tree-treenode') as HTMLElement;
    fireEvent.click(within(row).getByRole('button', { name: '更多操作: 登录' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '新建子模块' }));
    fireEvent.change(await screen.findByTestId('module-name-input'), { target: { value: '回归' } });
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    expect(await screen.findByText('已保存')).toBeTruthy();
    // 预选的上级模块随提交下发（弹窗上级目录下拉预选该目录行）。
    await waitFor(() => expect(lastPayload('modules/create')).toMatchObject({ name: '回归', parentId: 'mod-a' }));
    // 新建子模块后上级目录自动展开：新目录立刻可见，不用手动点开。
    await sideFindBy('回归');
  });

  it('无活跃占位时切回页面（focus）：自动静默刷新以反映对话侧直接生成的用例', async () => {
    let currentCases: UiCase[] = [];
    fixture.handlers['cases/list'] = () => ({
      items: currentCases,
      total: currentCases.length,
      page: 1,
      pageSize: 20,
      modules: [],
    });
    fixture.handlers['ai/page-runs'] = () => ({ runs: [] });

    renderTab();
    expect(await screen.findByText('当前版本还没有 UI 自动化用例')).toBeTruthy();

    currentCases = [caseRow(12, { code: 'UIC-0012', name: '直接对话生成的用例' })];
    window.dispatchEvent(new Event('focus'));

    expect(await screen.findByText('UIC-0012')).toBeTruthy();
    expect(state.fns.afterWrite).toHaveBeenCalledWith('status');
  });

  it('恢复型 casegen watch 基线竞态：先于首次列表落定时以首拍观测立基线，不误停轮询（J1dwnddMW813wPGq）', async () => {
    let jobAlive = true;
    let casesTotal = 45;
    let listCalls = 0;
    let runsCalls = 0;
    const pool = Array.from({ length: 45 }, (_, i) => caseRow(i + 1));
    fixture.handlers['cases/list'] = async () => {
      listCalls += 1;
      // 首次拉取刻意放慢：保证 mount 恢复型 watch（ai/page-runs）先于列表落定启动。
      if (listCalls === 1) await new Promise((resolve) => setTimeout(resolve, 30));
      return { items: pool.slice(0, casesTotal), total: casesTotal, page: 1, pageSize: 20, modules: [] };
    };
    fixture.handlers['ai/page-runs'] = () => {
      runsCalls += 1;
      return {
        runs: jobAlive
          ? [{ kind: 'casegen_job', runKey: 'rk-race', status: 'running', progress: null, startedAt: '', updatedAt: '' }]
          : [],
      };
    };

    renderTab();
    await screen.findByText('共 45 条');
    // mount 恢复型 watch 已带着存活占位启动（此时首次 cases/list 还没落定，基线未知）。
    await waitFor(() => expect(runsCalls).toBeGreaterThan(0));

    // 第一拍 focus 轮询：占位仍存活、首次列表此时才落定——不得把「总数从未知变已知」误判为落库停轮询。
    window.dispatchEvent(new Event('focus'));
    await waitFor(() => expect(runsCalls).toBe(2));
    // 轮询没有被误停：watch 仍在（page-runs 被再次调用且占位还在）。

    // 第二拍：对话侧生成完成并删掉占位 → 自动刷新列表与顶部计数。
    jobAlive = false;
    casesTotal = 46;
    pool.push(caseRow(46, { code: 'UIC-0046', name: '竞态修复后自动刷新的用例' }));
    window.dispatchEvent(new Event('focus'));
    expect(await screen.findByText('UIC-0046')).toBeTruthy();
    expect(state.fns.afterWrite).toHaveBeenCalledWith('status');
  });

  it('深链（生成UI自动化闭环）：test-cases 带参跳来自动打开 AI 生成弹窗并预选', async () => {
    // host.navigate 带来的导航参数（host.context.navigation）：来源标记 + 勾选的用例 id。
    state.hostOverrides.navigation = { source: 'tc', caseIds: 'uic-1,uic-2' };
    // 跨插件通道：提供方在位、cases.list@1 返回含预选 id 的清单（与真实互操作同构）。
    const bridge = window.PLUGIN_BRIDGE as unknown as Record<string, unknown>;
    bridge.listAvailable = (async () => [
      { pluginId: 'com.wharttest.test-cases', export: 'cases.list@1', available: true },
      { pluginId: 'com.wharttest.test-cases', export: 'cases.get@1', available: true },
    ]) as never;
    bridge.pluginCall = (async (_pluginId: string, exp: string) => {
      if (exp === 'cases.list@1') {
        return {
          items: [
            { id: 'uic-1', code: 'UIC-0001', name: '用例 1' },
            { id: 'uic-2', code: 'UIC-0002', name: '用例 2' },
          ],
          total: 2,
        };
      }
      return { items: [], total: 0 };
    }) as never;

    renderTab();
    // 弹窗自动打开，直接落在「从「测试用例」导入」页签（无需手点）。
    expect(await screen.findByRole('radio', { name: '从「测试用例」导入' })).toBeTruthy();
    // 清单拉取落定后预选生效：已选计数 = 预选 id ∩ 已加载条目 = 2（组默认收起，无需展开）。
    expect(await screen.findByText('已选 2 条')).toBeTruthy();
  });

  it('表头排序走服务端：排序变化回第一页，翻页保留排序参数', async () => {
    renderTab();
    await screen.findByText('UIC-0001');
    expect(lastPayload('cases/list')?.sortBy).toBeUndefined();

    fireEvent.click((document.querySelector('.ant-pagination-next') as HTMLElement).querySelector('button') as Element);
    await waitFor(() => expect(lastPayload('cases/list')).toMatchObject({ page: 2 }));

    const clickHeader = (label: string) => {
      const head = document.querySelector('.ant-table-thead') as HTMLElement;
      fireEvent.click(within(head).getByText(label));
    };
    clickHeader('名称');
    await waitFor(() =>
      expect(lastPayload('cases/list')).toMatchObject({ sortBy: 'name', sortDir: 'asc', page: 1 }),
    );
    clickHeader('名称');
    await waitFor(() =>
      expect(lastPayload('cases/list')).toMatchObject({ sortBy: 'name', sortDir: 'desc', page: 1 }),
    );

    fireEvent.click((document.querySelector('.ant-pagination-next') as HTMLElement).querySelector('button') as Element);
    await waitFor(() =>
      expect(lastPayload('cases/list')).toMatchObject({ page: 2, sortBy: 'name', sortDir: 'desc' }),
    );
  });
});
