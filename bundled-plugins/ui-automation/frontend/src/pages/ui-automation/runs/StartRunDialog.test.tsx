import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { UiAppProvider, useUiApp } from '../../../app/context';
import { UiAppShell } from '../../../app/UiAppShell';
import { HostProvider } from '../../../hooks/useHost';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';

/** Test-only probes: open the start-run dialog the way business slices would. */
function Probe() {
  const app = useUiApp();
  return (
    <>
      <button type="button" onClick={() => app.openStartRunDialog()}>open-start-empty</button>
      <button type="button" onClick={() => app.openStartRunDialog({ caseIds: ["c1"] })}>open-start-preselect</button>
    </>
  );
}

function renderHarness() {
  return render(
    <HostProvider>
      <AntdApp>
        <UiAppProvider>
          <Probe />
          <UiAppShell />
        </UiAppProvider>
      </AntdApp>
    </HostProvider>,
  );
}

const baseHandlers = {
  status: () => ({ counts: { cases: 2, suites: 1, runs: 0 }, engine: { ready: true }, onlineNodeCount: 2 }),
  'migration/legacy-environments': () => ({ items: [] }),
  'execution-nodes/list': () => ({ items: [
    { nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' },
    { nodeId: 'n2', name: '节点二', status: 'offline', osName: 'windows', arch: 'amd64' },
  ] }),
  'cases/list': () => ({ items: [
    { id: 'c1', code: 'TC-1', name: '登录成功' },
    { id: 'c2', code: 'TC-2', name: '搜索商品' },
  ], total: 2, page: 1, pageSize: 100 }),
  'suites/list': () => ({ items: [{ id: 's1', code: 'SU-1', name: '冒烟套件' }], total: 1, page: 1, pageSize: 100 }),
  'runs/start': () => ({ mode: 'node', runId: 'run-9', item: { id: 'run-9', code: 'RUN-9' } }),
  'runs/node-run': () => ({ ok: true }),
};

const baseRpc = {
  'host.project.environments': () => ({ items: [{ id: 'env-a', name: '测试环境', baseUrl: 'https://sut.example.test', isDefault: true }] }),
  'host.plugin.setup': () => ({ state: 'idle' }),
};

let fixture: BridgeFixture;

function invokeCalls(action: string): Record<string, unknown>[] {
  return fixture.invoke.mock.calls
    .filter((call: unknown[]) => call[0] === action)
    .map((call: unknown[]) => ((call[2] || {}) as Record<string, unknown>));
}

/** antd Modal 渲染进 body 门户；主工作区的用例页签同屏渲染用例名，查询一律圈定在弹窗内。 */
function dialogScope(): HTMLElement {
  // 以弹窗标题为锚点圈定范围：合并进来的用例页签可能携带自己的（隐藏）Modal。
  const title = screen.getByText('发起 UI 自动化执行');
  const el = (title.closest('.ant-modal') || title.parentElement) as HTMLElement | null;
  if (!el) throw new Error('start-run dialog not found');
  return el;
}

async function openDialog(probeName: string) {
  fireEvent.click(await screen.findByRole('button', { name: probeName }));
  await within(dialogScope()).findByText('发起 UI 自动化执行');
}

function openSelectByValue(scope: HTMLElement, label: string) {
  // antd v6（@rc-component/select）：mousedown 打开下拉的事件挂在 .ant-select 根元素上。
  const text = within(scope).getByText(label);
  const select = text.closest(".ant-select") as HTMLElement;
  fireEvent.mouseDown(select);
}

describe("StartRunDialog", () => {
  beforeEach(() => {
    removeBridge();
    fixture = installBridge({ handlers: { ...baseHandlers }, rpcHandlers: { ...baseRpc } });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('shows case & suite pickers when opened without preselection', async () => {
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    await within(dlg).findByText('冒烟套件');
    expect(within(dlg).getByText('登录成功')).toBeTruthy();
    // 弹窗自己的快速选择器走 pageSize 100（主工作区用例页签的列表请求是 pageSize 20）。
    expect(invokeCalls('cases/list').filter((c) => c.pageSize === 100).length).toBe(1);
    expect(invokeCalls('suites/list').length).toBe(1);
    // 节点默认选中恢复后的在线节点，选项文案「名称 · 在线状态 · 系统/架构」。
    expect(within(dlg).getByText('节点一 · 在线 · linux/amd64')).toBeTruthy();
  });

  it('disables confirm and hints when no online node exists', async () => {
    fixture.handlers['execution-nodes/list'] = () => ({ items: [{ nodeId: 'n2', name: '节点二', status: 'offline', osName: 'windows', arch: 'amd64' }] });
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    await within(dlg).findByText('冒烟套件');
    expect(within(dlg).getByText(/执行节点均离线/)).toBeTruthy();
    const runBtn = (await within(dlg).findByRole('button', { name: '运行' })) as HTMLButtonElement;
    expect(runBtn.disabled).toBe(true);
  });

  it('marks offline nodes as disabled options', async () => {
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    await within(dlg).findByText('冒烟套件');
    openSelectByValue(dlg, '节点一 · 在线 · linux/amd64');
    const offlineOpt = await screen.findByText('节点二 · 离线 · windows/amd64');
    const optEl = offlineOpt.closest(".ant-select-item-option") as HTMLElement | null;
    expect(optEl).toBeTruthy();
    expect(optEl?.className).toContain("ant-select-item-option-disabled");
  });

  it('switches only the engine hint text when the engine changes', async () => {
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    await within(dlg).findByText('冒烟套件');
    expect(within(dlg).getByText(/Playwright 步骤引擎同样在所选执行节点上真跑/)).toBeTruthy();
    openSelectByValue(dlg, 'Playwright 步骤引擎');
    fireEvent.click(await screen.findByText('whart-ui 模型驱动'));
    expect(await within(dlg).findByText(/由所选执行节点上的 whart-ui 以模型逐步决策执行/)).toBeTruthy();
    expect(within(dlg).queryByText(/Playwright 步骤引擎同样在所选执行节点上真跑/)).toBeNull();
  });

  it('does not send runs/start when nothing is picked', async () => {
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    await within(dlg).findByText('冒烟套件');
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    expect(invokeCalls('runs/start').length).toBe(0);
  });

  it('starts a run via runs/start then triggers runs/node-run and hands over to the shell', async () => {
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    const nameInput = within(dlg).getByLabelText('执行名称（留空自动生成）') as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: '冒烟回归' } });
    fireEvent.click(await within(dlg).findByRole('checkbox', { name: /SU-1/ }));
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    await waitFor(() => expect(invokeCalls('runs/start').length).toBe(1));
    expect(invokeCalls('runs/start')[0]).toEqual(expect.objectContaining({
      name: '冒烟回归',
      nodeId: 'n1',
      environmentId: 'env-a',
      headless: true,
      engine: 'playwright',
      caseIds: [],
      suiteIds: ['s1'],
    }));
    await waitFor(() => expect(invokeCalls('runs/node-run').length).toBe(1));
    expect(invokeCalls('runs/node-run')[0]).toEqual(expect.objectContaining({
      runId: 'run-9',
      nodeId: 'n1',
      nodeRun: { runId: 'run-9' },
    }));
    // 成功后壳接管：关弹窗 → 切 runs 页签 → 打开新执行详情；为支撑弹窗/抽屉常驻，主列表仍在 DOM。
    await waitFor(() => expect(screen.queryByText('发起 UI 自动化执行')).toBeNull());
    expect(screen.getByText('已启动执行 RUN-9')).toBeTruthy();
  });

  it('cancels + finalizes automatically when the node trigger fails', async () => {
    fixture.handlers['runs/node-run'] = () => { throw new Error('503 node_run_gateway_missing'); };
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    fireEvent.click(await within(dlg).findByRole('checkbox', { name: /TC-1/ }));
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    await waitFor(() => expect(invokeCalls('runs/node-finalize').length).toBe(1));
    expect(invokeCalls('runs/cancel')[0]).toEqual(expect.objectContaining({ runId: 'run-9' }));
    expect(invokeCalls('runs/node-finalize')[0]).toEqual(expect.objectContaining({ runId: 'run-9' }));
    expect(await screen.findByText(/节点执行触发失败：503 node_run_gateway_missing/)).toBeTruthy();
    await waitFor(() => expect(screen.queryByText('发起 UI 自动化执行')).toBeNull());
    // onStarted 未调用：壳不切页签、不打开详情。
    expect(screen.getByRole('button', { name: 'open-start-empty' })).toBeTruthy();
  });

  it('skips the picker when cases were preselected and sends them directly', async () => {
    renderHarness();
    const beforeCases = invokeCalls('cases/list').filter((c) => c.pageSize === 100).length;
    const beforeSuites = invokeCalls('suites/list').length;
    await openDialog('open-start-preselect');
    const dlg = dialogScope();
    expect(within(dlg).queryByText('冒烟套件')).toBeNull();
    // 预选跳过选择器：弹窗自己不再发 pageSize 100 的列表请求。
    expect(invokeCalls('cases/list').filter((c) => c.pageSize === 100).length).toBe(beforeCases);
    expect(invokeCalls('suites/list').length).toBe(beforeSuites);
    await within(dlg).findByText('节点一 · 在线 · linux/amd64');
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    await waitFor(() => expect(invokeCalls('runs/start').length).toBe(1));
    expect(invokeCalls('runs/start')[0]).toEqual(expect.objectContaining({ caseIds: ['c1'], suiteIds: [] }));
    await waitFor(() => expect(invokeCalls('runs/node-run').length).toBe(1));
  });

  it('toasts and stays closed when no cases or suites exist', async () => {
    fixture.handlers['cases/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 100 });
    fixture.handlers['suites/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 100 });
    renderHarness();
    fireEvent.click(await screen.findByRole('button', { name: 'open-start-empty' }));
    // toast 与主工作区用例页签的空态共用文案：容忍多命中，至少 toast 已出现。
    expect((await screen.findAllByText('当前版本还没有 UI 自动化用例')).length).toBeGreaterThan(0);
    await waitFor(() => expect(screen.queryByText('发起 UI 自动化执行')).toBeNull());
    expect(invokeCalls('runs/start').length).toBe(0);
  });

  it('shows an error toast and keeps the dialog when runs/start fails', async () => {
    fixture.handlers['runs/start'] = () => { throw new Error('run_queue_full'); };
    renderHarness();
    await openDialog('open-start-preselect');
    const dlg = dialogScope();
    await within(dlg).findByText('节点一 · 在线 · linux/amd64');
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    await waitFor(() => expect(invokeCalls('runs/start').length).toBe(1));
    expect(await screen.findByText('run_queue_full')).toBeTruthy();
    expect(within(dialogScope()).getByText('发起 UI 自动化执行')).toBeTruthy();
    expect(invokeCalls('runs/node-run').length).toBe(0);
  });

  it('queues with an info toast (no cancel compensation) when the project slot is busy', async () => {
    // WHTEST-2404：触发回执 queued=true = 项目已有执行在跑、本条已排队——不是失败，
    // 不走 cancel+finalize 补偿，壳照常接管关弹窗。
    fixture.handlers['runs/node-run'] = () => ({ ok: true, queued: true });
    renderHarness();
    await openDialog('open-start-empty');
    const dlg = dialogScope();
    fireEvent.click(await within(dlg).findByRole('checkbox', { name: /TC-1/ }));
    fireEvent.click(within(dlg).getByRole('button', { name: '运行' }));
    await waitFor(() => expect(invokeCalls('runs/node-run').length).toBe(1));
    expect(await screen.findByText(
      '项目已有执行在进行，本次执行已加入排队，前一条结束后自动开始',
    )).toBeTruthy();
    expect(invokeCalls('runs/cancel').length).toBe(0);
    expect(invokeCalls('runs/node-finalize').length).toBe(0);
    await waitFor(() => expect(screen.queryByText('发起 UI 自动化执行')).toBeNull());
  });
});