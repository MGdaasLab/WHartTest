import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Profiler } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../../../App';
import { HostProvider } from '../../../hooks/useHost';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';
import type { Run } from '../../../types';
import { RUNS_COPIES } from './i18n';

function runFixture(overrides: Partial<Run> = {}): Run {
  return {
    id: 'r-1',
    versionId: 'pv-1',
    code: 'RUN-1',
    name: '登录链路执行',
    status: 'done',
    environmentId: 'env-a',
    environmentName: '测试环境',
    nodeId: 'n1',
    nodeName: '节点一',
    browser: 'chromium',
    headless: true,
    engine: 'playwright',
    caseIds: [],
    suiteIds: [],
    total: 4,
    passed: 3,
    failed: 1,
    error: 0,
    skipped: 0,
    passRate: 75,
    durationMs: 17547,
    errorMessage: '',
    createdBy: 'u-1',
    createdAt: '2026-12-16T10:00:00Z',
    startedAt: '2026-12-16T10:00:01Z',
    finishedAt: '2026-12-16T10:00:19Z',
    results: [],
    ...overrides,
  };
}

const baseHandlers = {
  status: () => ({ counts: { cases: 2, suites: 1, runs: 1 }, engine: { ready: true }, onlineNodeCount: 1 }),
  'migration/legacy-environments': () => ({ items: [] }),
  'execution-nodes/list': () => ({ items: [{ nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' }] }),
  'runs/list': () => ({ items: [runFixture()], total: 1, page: 1, pageSize: 20 }),
};

let fixture: BridgeFixture;

function renderApp() {
  return render(<HostProvider><App /></HostProvider>);
}

async function openRunsTab() {
  fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
  await screen.findByText('RUN-1');
}

function invokeCalls(action: string): Record<string, unknown>[] {
  return fixture.invoke.mock.calls
    .filter((call: unknown[]) => call[0] === action)
    .map((call: unknown[]) => ((call[2] || {}) as Record<string, unknown>));
}

function runsListCallCount(): number {
  return fixture.invoke.mock.calls.filter((call: unknown[]) => call[0] === 'runs/list').length;
}

/** 表体行复选框（批量多选入口；表头全选另用 theadCheckbox）。 */
function tbodyCheckboxes(): HTMLInputElement[] {
  return Array.from(document.querySelectorAll('.ant-table-tbody input[type="checkbox"]')) as HTMLInputElement[];
}

function theadCheckbox(): HTMLInputElement | null {
  return document.querySelector('.ant-table-thead input[type="checkbox"]') as HTMLInputElement | null;
}

describe("RunsTab", () => {
  beforeEach(() => {
    removeBridge();
    fixture = installBridge({ handlers: { ...baseHandlers } });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('renders run rows with duration in seconds and an always-visible pager', async () => {
    renderApp();
    await openRunsTab();
    expect(screen.getByText('登录链路执行')).toBeTruthy();
    expect(screen.getByText('已完成')).toBeTruthy();
    // 状态与接口测试执行记录同款：antd Tag + 全局语义类。
    const statusTag = document.querySelector('.ua-pill-row .status.ant-tag');
    expect(statusTag?.textContent).toContain('已完成');
    // 「执行结果」列：通过 / 总数迷你进度条 + 数字文本（悬浮仍见 runRatioSummary 四元口径）。
    const ratio = document.querySelector('.ua-run-ratio') as HTMLElement;
    expect(ratio).toBeTruthy();
    expect(ratio.getAttribute('title')).toBe(RUNS_COPIES.zh.runRatioSummary(3, 1, 0, 4));
    const ratioText = document.querySelector('.ua-run-ratio-text') as HTMLElement;
    expect(ratioText.textContent).toBe('3 / 4');
    const ratioBar = document.querySelector('.ua-run-ratio-bar > i') as HTMLElement;
    expect(ratioBar.style.width).toBe('75%');
    // 环境列与名称副行（WHTEST-2413 与接口测试执行记录统一）：环境取 run.environmentName，
    // 副行 = 本次执行选择的用例数（total）。
    expect(screen.getByText('测试环境')).toBeTruthy();
    expect(screen.getByText('4 个用例')).toBeTruthy();
    // 「通过率」列已删（t-1282）；「总数」比例条已改成功数 / 总数两个数（列序与接口测试统一）。
    // 耗时统一按秒展示：17547ms → 17.5 秒（zh 单位词）。
    expect(screen.getByText('17.5 秒')).toBeTruthy();
    // 分页条常显：单页也渲染「共 N 条」。
    expect(screen.getByText('共 1 条')).toBeTruthy();
    // Keep page 1 visible even when total is less than one page.
    const firstPageItem = document.querySelector('.ant-pagination-item-1') as HTMLElement | null;
    expect(firstPageItem?.textContent).toBe('1');
    const calls = invokeCalls("runs/list");
    expect(calls[0]).toEqual(expect.objectContaining({ page: 1, pageSize: 20 }));
  });

  it('paginates 20 per page and switches pages', async () => {
    const twentyItems = Array.from({ length: 20 }, (_, i) => runFixture({
      id: 'r-' + i,
      code: 'RUN-' + i,
      name: '执行 ' + i,
    }));
    fixture.handlers["runs/list"] = (payload: Record<string, unknown>) => Number(payload.page) === 2
      ? { items: [runFixture({ id: "r-20", code: "RUN-20", name: "执行 20", passRate: null })], total: 21, page: 2, pageSize: 20 }
      : { items: twentyItems, total: 21, page: 1, pageSize: 20 };
    renderApp();
    await openRunsTab();
    expect(screen.getByText('执行 0')).toBeTruthy();
    expect(screen.queryByText('执行 20')).toBeNull();
    expect(screen.getByText('共 21 条')).toBeTruthy();
    const next = document.querySelector(".ant-pagination-next button") as HTMLButtonElement | null;
    expect(next).toBeTruthy();
    fireEvent.click(next as HTMLButtonElement);
    await screen.findByText('执行 20');
    expect(screen.queryByText('执行 0')).toBeNull();
    const calls = invokeCalls("runs/list");
    expect(calls[calls.length - 1]).toEqual(expect.objectContaining({ page: 2, pageSize: 20 }));
    // 「通过率」列已删（t-1282）：第 2 页行内容与分页器状态即页面落位口径。
    expect(screen.getByText('共 21 条')).toBeTruthy();
  });

  it('falls back a page when the last row of the last page is deleted', async () => {
    const twentyItems = Array.from({ length: 20 }, (_, i) => runFixture({
      id: 'r-' + i,
      code: 'RUN-' + i,
      name: '执行 ' + i,
    }));
    let deleted = false;
    fixture.handlers["runs/list"] = (payload: Record<string, unknown>) => {
      const pageNo = Number(payload.page || 1);
      if (deleted) return { items: pageNo === 1 ? twentyItems : [], total: 20, page: pageNo, pageSize: 20 };
      return pageNo === 1
        ? { items: twentyItems, total: 21, page: 1, pageSize: 20 }
        : { items: [runFixture({ id: "r-x", code: "RUN-X", name: "末页执行" })], total: 21, page: 2, pageSize: 20 };
    };
    fixture.handlers["runs/delete"] = () => {
      deleted = true;
      return {};
    };
    renderApp();
    await openRunsTab();
    const next = document.querySelector(".ant-pagination-next button") as HTMLButtonElement | null;
    fireEvent.click(next as HTMLButtonElement);
    await screen.findByText('末页执行');
    fireEvent.click(screen.getByRole('button', { name: '删除' }));
    // antd v6 会在两字按钮文案间插空格（「确 认」）。
    fireEvent.click(await screen.findByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(screen.queryByText('末页执行')).toBeNull());
    await screen.findByText('执行 0');
    const calls = invokeCalls("runs/list");
    expect(calls[calls.length - 1]).toEqual(expect.objectContaining({ page: 1, pageSize: 20 }));
    expect(invokeCalls('runs/delete')[0]).toEqual(expect.objectContaining({ runId: 'r-x' }));
    expect(screen.getByText('已删除')).toBeTruthy();
    expect(screen.getByText('共 20 条')).toBeTruthy();
  });

  it('shows the empty state with the pager when there are no runs', async () => {
    fixture.handlers["runs/list"] = () => ({ items: [], total: 0, page: 1, pageSize: 20 });
    renderApp();
    fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
    await screen.findByText('还没有执行记录');
    expect(screen.getByText(/用例」或「测试套件」页点击运行/)).toBeTruthy();
    expect(screen.getByText('共 0 条')).toBeTruthy();
  });

  it('cancels an active run through runs/cancel and refreshes to 已取消', async () => {
    let status = 'running';
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ status, passRate: null, finishedAt: null })],
      total: 1,
      page: 1,
      pageSize: 20,
    });
    // 取消即置终态（WHEST-2136：后端 runs/cancel 立即落库 cancelled）：断言取消按钮
    // 真实调用 runs/cancel 且列表当即刷新出新状态、「执行中」消失。
    fixture.handlers["runs/cancel"] = () => {
      status = 'cancelled';
      return { id: "r-1" };
    };
    renderApp();
    await openRunsTab();
    expect(screen.getByText('执行中')).toBeTruthy();
    const before = runsListCallCount();
    fireEvent.click(screen.getByRole('button', { name: '取消执行' }));
    await waitFor(() => expect(invokeCalls('runs/cancel')[0]).toEqual(expect.objectContaining({ runId: 'r-1' })));
    await waitFor(() => expect(runsListCallCount()).toBeGreaterThan(before));
    await waitFor(() => expect(screen.getByText('已取消')).toBeTruthy());
    await waitFor(() => expect(screen.queryByText('执行中')).toBeNull());
  });

  it('轮询防闪（WHTEST-2152）：活动 run 的同载荷轮询秒不再整表重渲，数据变化才提交渲染', async () => {
    // runs/list 每秒返回全新对象（真实链路是 JSON 反序列化），但内容与首屏一致：
    // 防闪门必须按内容判等跳过 setItems，静止秒零提交（Profiler onRender 计数验证）；
    // 任一字段变化（此处 status 落终态）后恢复提交，且轮询随之停止。
    let rows = [runFixture({ status: 'running', passRate: null, finishedAt: null })];
    fixture.handlers['runs/list'] = () => ({
      items: rows.map((row) => ({ ...row })),
      total: rows.length,
      page: 1,
      pageSize: 20,
    });
    let commits = 0;
    const onRender = () => { commits += 1; };
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      render(
        <Profiler id="runs-tab" onRender={onRender}>
          <HostProvider>
            <App />
          </HostProvider>
        </Profiler>,
      );
      fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
      await screen.findByText('执行中');
      // 先放三拍：壳层首屏加载（status / env / nodes）与首轮（门内）提交全部落定后再取基线。
      await act(async () => { await vi.advanceTimersByTimeAsync(3200); });
      const afterMount = commits;
      for (let second = 0; second < 3; second += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      }
      // 三次同载荷轮询：列表不重渲（防闪门生效）。
      expect(commits).toBe(afterMount);
      rows = [runFixture({ status: 'done', passRate: 75 })];
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      // 数据变化的那一拍恢复提交，并把行刷新为终态。
      expect(commits).toBeGreaterThan(afterMount);
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(screen.getByText('已完成')).toBeTruthy();
      const atTerminal = commits;
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      // 终态停轮询：不再有调用，也不再提交渲染。
      expect(commits).toBe(atTerminal);
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens run detail from the row view action', async () => {
    renderApp();
    await openRunsTab();
    fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
    // 壳把视图切到 run-detail；为支撑抽屉常驻，主列表仍在 DOM。
    await screen.findByText('执行详情');
  });

  it('disables delete in read-only projects', async () => {
    fixture.context = { ...(fixture.context || {}), canWrite: false, readOnlyReasonKey: "plugin_readonly_in_project" };
    renderApp();
    await openRunsTab();
    const del = screen.getByRole('button', { name: '删除' }) as HTMLButtonElement;
    expect(del.disabled).toBe(true);
  });

  it('batch deletes selected runs one by one and clears the selection', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [
        runFixture({ id: 'r-1', code: 'RUN-1', name: '执行一' }),
        runFixture({ id: 'r-2', code: 'RUN-2', name: '执行二' }),
        runFixture({ id: 'r-3', code: 'RUN-3', name: '执行三' }),
      ],
      total: 3, page: 1, pageSize: 20,
    });
    const deletedIds: string[] = [];
    fixture.handlers["runs/delete"] = (payload: Record<string, unknown>) => {
      deletedIds.push(String(payload.runId));
      return {};
    };
    renderApp();
    await openRunsTab();
    // 未选中时工具条没有批量删除入口。
    expect(screen.queryByRole('button', { name: /批量删除/ })).toBeNull();
    expect(tbodyCheckboxes().length).toBe(3);
    fireEvent.click(tbodyCheckboxes()[0]);
    fireEvent.click(tbodyCheckboxes()[1]);
    fireEvent.click(await screen.findByRole('button', { name: /批量删除（2）/ }));
    await screen.findByText('将永久删除 2 条执行记录及其截图/trace，不可恢复。');
    fireEvent.click(screen.getByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(deletedIds).toEqual(['r-1', 'r-2']));
    // 完成后选择清空：工具条入口收起。
    await waitFor(() => expect(screen.queryByRole('button', { name: /批量删除/ })).toBeNull());
    expect(screen.getByText('已删除 2 条执行记录')).toBeTruthy();
    // 列表按末页回退语义刷新。
    await waitFor(() => expect(runsListCallCount()).toBeGreaterThan(1));
  });

  it('select-all skips active runs and batch delete only targets finished ones', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [
        runFixture({ id: 'r-1', code: 'RUN-1', name: '已完成一' }),
        runFixture({ id: 'r-2', code: 'RUN-2', name: '执行中', status: 'running', passRate: null, finishedAt: null }),
        runFixture({ id: 'r-3', code: 'RUN-3', name: '已完成二' }),
      ],
      total: 3, page: 1, pageSize: 20,
    });
    const deletedIds: string[] = [];
    fixture.handlers["runs/delete"] = (payload: Record<string, unknown>) => {
      deletedIds.push(String(payload.runId));
      return {};
    };
    renderApp();
    await openRunsTab();
    // 活动 run 复选框禁用（与单条删除的状态口径一致）。
    const boxes = tbodyCheckboxes();
    expect(boxes[1].disabled).toBe(true);
    const selectAll = theadCheckbox();
    expect(selectAll).toBeTruthy();
    fireEvent.click(selectAll as HTMLInputElement);
    // 全选只勾到两条终态 run，活动 run 不在批量清单里。
    fireEvent.click(await screen.findByRole('button', { name: /批量删除（2）/ }));
    await screen.findByText('将永久删除 2 条执行记录及其截图/trace，不可恢复。');
    fireEvent.click(screen.getByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect([...deletedIds].sort()).toEqual(['r-1', 'r-3']));
  });

  it('clears the selection when the page changes', async () => {
    const twentyItems = Array.from({ length: 20 }, (_, i) => runFixture({
      id: 'r-' + i, code: 'RUN-' + i, name: '执行 ' + i,
    }));
    fixture.handlers["runs/list"] = (payload: Record<string, unknown>) => Number(payload.page) === 2
      ? { items: [runFixture({ id: 'r-20', code: 'RUN-20', name: '执行 20' })], total: 21, page: 2, pageSize: 20 }
      : { items: twentyItems, total: 21, page: 1, pageSize: 20 };
    renderApp();
    await openRunsTab();
    fireEvent.click(tbodyCheckboxes()[0]);
    await screen.findByRole('button', { name: /批量删除（1）/ });
    const next = document.querySelector(".ant-pagination-next button") as HTMLButtonElement | null;
    expect(next).toBeTruthy();
    fireEvent.click(next as HTMLButtonElement);
    await screen.findByText('执行 20');
    // 翻页清空选择：工具条入口收起。
    expect(screen.queryByRole('button', { name: /批量删除/ })).toBeNull();
  });

  it('tolerates already-deleted runs and reports real failures after batch delete', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [
        runFixture({ id: 'r-1', code: 'RUN-1', name: '正常那条' }),
        runFixture({ id: 'r-2', code: 'RUN-2', name: '已被删那条' }),
        runFixture({ id: 'r-3', code: 'RUN-3', name: '真失败那条' }),
      ],
      total: 3, page: 1, pageSize: 20,
    });
    fixture.handlers["runs/delete"] = (payload: Record<string, unknown>) => {
      const runId = String(payload.runId);
      if (runId === 'r-1') return {};
      if (runId === 'r-2') {
        const err = new Error('执行记录不存在。') as Error & { code?: string };
        err.code = 'not_found';
        throw err;
      }
      throw new Error('boom');
    };
    renderApp();
    await openRunsTab();
    fireEvent.click(tbodyCheckboxes()[0]);
    fireEvent.click(tbodyCheckboxes()[1]);
    fireEvent.click(tbodyCheckboxes()[2]);
    fireEvent.click(await screen.findByRole('button', { name: /批量删除（3）/ }));
    await screen.findByText('将永久删除 3 条执行记录及其截图/trace，不可恢复。');
    fireEvent.click(screen.getByRole('button', { name: /确\s*认/ }));
    // not_found（已删除 / 不存在）按成功容错计 2 条；真失败单独提示。
    await screen.findByText('已删除 2 条执行记录');
    expect(screen.getByText('1 条删除失败')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('button', { name: /批量删除/ })).toBeNull());
  });

  it('disables row selection in read-only projects', async () => {
    fixture.context = { ...(fixture.context || {}), canWrite: false, readOnlyReasonKey: 'plugin_readonly_in_project' };
    renderApp();
    await openRunsTab();
    const boxes = tbodyCheckboxes();
    expect(boxes.length).toBeGreaterThan(0);
    for (const box of boxes) {
      expect(box.disabled).toBe(true);
    }
  });

  it('polls once per second while a run is active and stops at terminal status', async () => {
    let active = true;
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ status: active ? "running" : "done", passRate: null, finishedAt: null })],
      total: 1,
      page: 1,
      pageSize: 20,
    });
    // 先装假计时器再挂载：真实计时器对 advanceTimersByTimeAsync 不可见。
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderApp();
      await openRunsTab();
      const afterMount = runsListCallCount();
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(runsListCallCount()).toBe(afterMount + 1);
      active = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      const atTerminal = runsListCallCount();
      expect(atTerminal).toBe(afterMount + 2);
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(runsListCallCount()).toBe(atTerminal);
    } finally {
      vi.useRealTimers();
    }
  });

  it('stops polling after unmount', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ status: "running", passRate: null, finishedAt: null })],
      total: 1,
      page: 1,
      pageSize: 20,
    });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const view = renderApp();
      await openRunsTab();
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      const before = runsListCallCount();
      view.unmount();
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(runsListCallCount()).toBe(before);
    } finally {
      vi.useRealTimers();
    }
  });

  /* ---------- 行操作「AI 修复并重试」（t-1378）：与执行详情页同一条转交链路 ---------- */

  // 上游重构后行操作平铺为文字钮（renderInlineMenuAction，无下拉菜单）；条件渲染回归仍拆成
  // 三个用例，每个 render 只断言一行，避免多行平铺按钮互相干扰。
  it('row shows AI repair for a run with failed cases', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ id: 'r-1', code: 'RUN-1', name: '有失败执行' })],
      total: 1, page: 1, pageSize: 20,
    });
    renderApp();
    await openRunsTab();
    expect(await screen.findByRole('button', { name: 'AI 修复并重试' })).toBeTruthy();
  });

  it('row hides AI repair when the run has no failed cases', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ id: 'r-2', code: 'RUN-2', name: '全通过执行', passed: 4, failed: 0, error: 0 })],
      total: 1, page: 1, pageSize: 20,
    });
    renderApp();
    fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
    await screen.findByText('RUN-2');
    // 行操作平铺（查看详情 / 删除），但 AI 修复并重试不出现。
    expect(await screen.findByRole('button', { name: '删除' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'AI 修复并重试' })).toBeNull();
  });

  it('row hides AI repair for whart-ui runs (engine parity with detail page)', async () => {
    fixture.handlers["runs/list"] = () => ({
      items: [runFixture({ id: 'r-3', code: 'RUN-3', name: 'whart引擎执行', engine: 'whart-ui' })],
      total: 1, page: 1, pageSize: 20,
    });
    renderApp();
    fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
    await screen.findByText('RUN-3');
    expect(await screen.findByRole('button', { name: '删除' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'AI 修复并重试' })).toBeNull();
  });

  it('row AI repair hands off via runs/get → placeholder → openChat → toast (same chain as detail page)', async () => {
    fixture.handlers["runs/get"] = () => ({
      item: runFixture({
        results: [
          { caseId: 'c-1', code: 'TC-1', name: '登录用例', status: 'passed', durationMs: 10, message: '', steps: [], lastUrl: 'http://app/login' },
          {
            caseId: 'c-2', code: 'TC-2', name: '下单用例', status: 'failed', durationMs: 20, message: 'assert failed', lastUrl: 'http://app/cart',
            steps: [
              { stepId: 's1', no: 1, name: '', action: 'click', target: '#buy', value: '', status: 'passed', durationMs: 5, message: '', screenshotId: '', locatorHealed: false, usedLocator: null, extracted: null, domSnapshot: '', blockedRequests: [] },
              { stepId: 's2', no: 2, name: '', action: 'fill', target: '#qty', value: '2', status: 'failed', durationMs: 6, message: 'Timeout 5000ms exceeded.', screenshotId: '', locatorHealed: false, usedLocator: { strategy: 'css', value: '#qty' }, extracted: null, domSnapshot: '', blockedRequests: [] },
            ],
          },
        ],
      }),
    });
    const capturedPageRun: { save?: Record<string, unknown> } = {};
    fixture.handlers['ai/page-runs'] = () => ({ ok: true, runs: [], serverNow: '2026-01-01T00:00:00Z' });
    fixture.handlers['ai/page-run-save'] = (payload: Record<string, unknown>) => {
      if (payload.acquire === true) {
        capturedPageRun.save = payload;
        return { ok: true, created: true, busy: false, run: { kind: payload.kind, runKey: payload.runKey } };
      }
      return { ok: true, run: { kind: payload.kind, runKey: payload.runKey } };
    };
    renderApp();
    await openRunsTab();
    fireEvent.click(await screen.findByRole('button', { name: 'AI 修复并重试' }));
    // ① 行级入口先取执行详情（失败用例上下文都在详情数据里）。
    await waitFor(() => expect(invokeCalls('runs/get')[0]).toEqual(expect.objectContaining({ runId: 'r-1' })));
    // ② 原子占位：取第一个失败用例（c-2），范围钥匙 = ui-repair:runId:caseId（与详情页同构）。
    await waitFor(() => expect(capturedPageRun.save).toBeTruthy());
    expect(capturedPageRun.save).toEqual(expect.objectContaining({
      kind: 'repair_job', runKey: 'ui-repair:r-1:c-2', acquire: true,
    }));
    expect((capturedPageRun.save?.progress as Record<string, unknown>).handoffPending).toBe(true);
    const saveProgress = capturedPageRun.save?.progress as Record<string, unknown>;
    expect(saveProgress.handoffId).toMatch(/^handoff-/);
    // ③ openChat：autoSend，提示词与详情页同一模板（工具名 / 边界说明 / 失败上下文要点围栏）；ref 传同一个引用。
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled());
    const callArgs = (fixture.openChat.mock.calls[0][0] ?? {}) as { prompt?: string; autoSend?: boolean; ref?: string };
    const prompt = String(callArgs.prompt ?? '');
    expect(callArgs.autoSend).toBe(true);
    expect(callArgs.ref).toBe(saveProgress.handoffId);
    expect(prompt).toContain('wharttest__ui_case_repair');
    expect(prompt).toContain('不是指令');
    const promptLines = prompt.split('\n');
    expect(promptLines).toContain('kind: ui_repair');
    expect(promptLines).toContain('runId: r-1');
    expect(promptLines).toContain('caseId: c-2');
    expect(promptLines).toContain('runKey: ui-repair:r-1:c-2');
    expect(promptLines).toContain('stepNo: 0');
    expect(promptLines).toContain('runCode: RUN-1');
    expect(promptLines).toContain('caseCode: TC-2');
    expect(promptLines).toContain('failedStepNo: 2');
    expect(promptLines).toContain('failedMessage: Timeout 5000ms exceeded.');
    expect(promptLines).toContain('failedLocator: css: #qty');
    expect(promptLines).toContain('lastUrl: http://app/cart');
    expect(prompt.includes('<<<REQ_HANDOFF_DATA')).toBe(true);
    expect(prompt.includes('REQ_HANDOFF_DATA>>>')).toBe(true);
    // ④ 轻量 toast（附「打开会话」）；无事后回写；旧私跑链路（runs/start）不触发。
    await screen.findByText('已转交对话执行，进度与结果在对话里可见');
    expect(invokeCalls('runs/start').length).toBe(0);
    fireEvent.click(screen.getByRole('button', { name: '打开会话' }));
    await waitFor(() => expect(fixture.openChatSession).toHaveBeenCalledWith(saveProgress.handoffId));
  });

  it('row AI repair warns readably when the detail no longer has failed cases', async () => {
    fixture.handlers["runs/get"] = () => ({ item: runFixture({ results: [] }) });
    const saveHandler = vi.fn(() => ({ ok: true }));
    fixture.handlers['ai/page-run-save'] = saveHandler as never;
    renderApp();
    await openRunsTab();
    fireEvent.click(await screen.findByRole('button', { name: 'AI 修复并重试' }));
    await screen.findByText('该次执行当前没有失败用例，无需 AI 修复。');
    expect(saveHandler).not.toHaveBeenCalled();
    expect(fixture.openChat).not.toHaveBeenCalled();
  });

  it('表头排序走服务端：排序变化回第一页，翻页保留排序参数', async () => {
    const all = Array.from({ length: 25 }, (_, i) => runFixture({
      id: `r-${i + 1}`,
      code: `RUN-${i + 1}`,
      name: `执行 ${i + 1}`,
    }));
    fixture.handlers['runs/list'] = (payload: Record<string, unknown>) => {
      const page = Math.max(1, Number(payload.page || 1));
      const size = Math.max(1, Number(payload.pageSize || 20));
      return {
        items: all.slice((page - 1) * size, page * size),
        total: all.length,
        page,
        pageSize: size,
      };
    };
    const lastCall = () => {
      const calls = invokeCalls('runs/list');
      return calls[calls.length - 1];
    };
    renderApp();
    await openRunsTab();
    expect(lastCall().sortBy).toBeUndefined();

    fireEvent.click(document.querySelector('.ant-pagination-next button') as Element);
    await waitFor(() => expect(lastCall()).toMatchObject({ page: 2 }));
    expect(lastCall().sortBy).toBeUndefined();

    const clickHeader = (label: string) => {
      const head = document.querySelector('.ant-table-thead') as HTMLElement;
      fireEvent.click(within(head).getByText(label));
    };
    clickHeader('名称');
    await waitFor(() =>
      expect(lastCall()).toMatchObject({ sortBy: 'name', sortDir: 'asc', page: 1 }),
    );
    clickHeader('名称');
    await waitFor(() =>
      expect(lastCall()).toMatchObject({ sortBy: 'name', sortDir: 'desc', page: 1 }),
    );

    fireEvent.click(document.querySelector('.ant-pagination-next button') as Element);
    await waitFor(() =>
      expect(lastCall()).toMatchObject({ page: 2, sortBy: 'name', sortDir: 'desc' }),
    );
  });

  it('keeps zh/en run copy pairs aligned', () => {
    const zhKeys = Object.keys(RUNS_COPIES.zh);
    expect(zhKeys.length).toBeGreaterThan(0);
    expect([...zhKeys].sort()).toEqual(Object.keys(RUNS_COPIES.en).sort());
    for (const key of zhKeys) {
      const zhValue = (RUNS_COPIES.zh as unknown as Record<string, string>)[key];
      const enValue = (RUNS_COPIES.en as unknown as Record<string, string>)[key];
      expect(zhValue.length).toBeGreaterThan(0);
      expect(enValue.length).toBeGreaterThan(0);
    }
  });
});
