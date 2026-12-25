/**
 * Smoke test: the page shell renders through the antd providers against a fake bridge —
 * header (title / environment select), the three tabs with status counts, and
 * the version-required notice when no version is selected.
 */
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import App from './App';
import { HostProvider } from './hooks/useHost';
import { EnvsProvider } from './hooks/useEnvs';

type RpcHandler = (method: string, params?: Record<string, unknown>) => unknown;
let rpcHandler: RpcHandler = () => ({});
/** host.dataChanged 订阅捕获：用例里手动触发，验证静默刷新扇出。 */
let dataChangedCb: ((payload: Record<string, unknown>) => void) | null = null;

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => Promise.resolve(rpcHandler(method))),
  invoke: vi.fn((action: string, method: 'GET' | 'POST') => {
    if (action === 'status') {
      return Promise.resolve({
        ok: true,
        hasVersion: false,
        versionScope: 'all',
        counts: { apis: 3, tests: 5, scenarios: 2, environments: 1, runs: 7 },
        lastRun: null,
        defaultEnvironmentId: null,
        activeRunId: null,
      });
    }
    return Promise.resolve({ ok: true, items: [], total: 0, page: 1, pageSize: 20 });
  }),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(),
  reportHeight: vi.fn(),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  onDataChanged: vi.fn((cb: (payload: Record<string, unknown>) => void) => {
    dataChangedCb = cb;
    return () => undefined;
  }),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

const hostContext = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p-1', name: '演示项目' },
  versions: [{ id: 'v-1', name: 'V1', status: 'in_progress' }],
  version: { id: '', name: '' },
  versionScope: 'all',
};

describe('api-testing page shell', () => {
  /** 页签条（Segmented）当前选中项的文字。 */
  const selectedTab = () =>
    document.querySelector('.at-tabs .ant-segmented-item-selected')?.textContent ?? '';

  beforeEach(() => {
    rpcHandler = (method) => (method === 'host.context' ? hostContext : {});
    rpcHandler = ((method: string, params?: Record<string, unknown>) =>
      method === 'host.context'
        ? hostContext
        : method === 'host.project.environments'
          ? { items: [{ id: 'env-1', name: '测试环境', baseUrl: 'http://api.test', isDefault: true }] }
          : {}) as RpcHandler;
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('renders header, tabs and status counts through the host providers', async () => {
    const { container } = render(
      <HostProvider>
        <EnvsProvider>
          <App />
        </EnvsProvider>
      </HostProvider>,
    );
    // 页头标题已删（t-1299）：以页签与计数为渲染锚点。
    await waitFor(() => screen.getByRole('radio', { name: /接口/ }));
    screen.getByRole('radio', { name: /场景用例/ });
    screen.getByRole('radio', { name: /执行记录/ });
    // 环境下拉与页签合并为一行（t-1303）：唯一 at-head-row 内左页签、右环境下拉。
    const headRows = container.querySelectorAll('.at-head-row');
    expect(headRows).toHaveLength(1);
    expect(headRows[0].querySelector('.at-tabs')).not.toBeNull();
    expect(headRows[0].querySelector('.at-head-tools .at-env-select')).not.toBeNull();
    // Tab badges come from the status action.
    await waitFor(() => screen.getByText('3'));
    // The environment select offers the host-provided option plus "no environment".
    screen.getAllByText('测试环境');
    // With no version selected the page shows the version-required notice.
    expect(container.querySelector('.at-notice')).not.toBeNull();
  });

  it('silently refetches status and reloads tabs on host.dataChanged (AI write tools)', async () => {
    render(
      <HostProvider>
        <EnvsProvider>
          <App />
        </EnvsProvider>
      </HostProvider>,
    );
    await waitFor(() => screen.getByRole('radio', { name: /接口/ }));
    await waitFor(() => expect(bridge.onDataChanged).toHaveBeenCalledTimes(1));
    expect(dataChangedCb).toBeTypeOf('function');
    const statusCallsBefore = bridge.invoke.mock.calls.filter(([action]) => action === 'status').length;
    expect(statusCallsBefore).toBeGreaterThan(0);
    // 生成编排工具落库后的弱通知：刷新状态徽标并扇出全部页签重拉（WHTEST-2274）。
    dataChangedCb?.({ pluginId: 'com.wharttest.api-testing', reason: 'ai_tool' });
    await waitFor(() => {
      const statusCalls = bridge.invoke.mock.calls.filter(([action]) => action === 'status').length;
      expect(statusCalls).toBeGreaterThan(statusCallsBefore);
    });
  });

  it('opens the run named by host.context.navigation.runId on the runs tab (notification deep link)', async () => {
    // 通知中心的「执行结束」带 ?runId=<执行 id>：宿主经 host.context 的 navigation 交进来，
    // 页面切到执行记录并直接按 id 拉这次执行（不必先翻列表把编号换成 id）。
    const baseHandler = rpcHandler;
    rpcHandler = (method, params) =>
      method === 'host.context' ? { ...hostContext, navigation: { runId: 'run-1' } } : baseHandler(method, params);
    render(
      <HostProvider>
        <EnvsProvider>
          <App />
        </EnvsProvider>
      </HostProvider>,
    );
    await waitFor(() =>
      expect(bridge.invoke).toHaveBeenCalledWith(
        'runs/get',
        'GET',
        expect.objectContaining({ id: 'run-1' }),
      ),
    );
    expect(selectedTab()).toContain('执行记录');
  });

  it('stays on the first tab when the host navigation carries no run', async () => {
    render(
      <HostProvider>
        <EnvsProvider>
          <App />
        </EnvsProvider>
      </HostProvider>,
    );
    await waitFor(() => expect(bridge.onDataChanged).toHaveBeenCalledTimes(1));
    expect(bridge.invoke.mock.calls.some(([action]) => action === 'runs/get')).toBe(false);
    expect(selectedTab()).toContain('接口');
  });
});
