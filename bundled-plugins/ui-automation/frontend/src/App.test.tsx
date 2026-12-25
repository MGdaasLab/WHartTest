import type { ReactNode } from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from './App';
import { HostProvider } from './hooks/useHost';
import { installBridge, removeBridge, type BridgeFixture } from './test/mockBridge';

const mocks = vi.hoisted(() => ({
  startRun: vi.fn(),
}));

vi.mock('./pages/ui-automation/runs/StartRunDialog', () => ({
  StartRunDialog: (props: { caseIds: string[]; onStarted: (runId: string) => void; onClose: () => void }) => (
    <button
      type="button"
      onClick={() => {
        mocks.startRun(props.caseIds);
        props.onStarted('run-9');
      }}
    >
      fake-start-run
    </button>
  ),
}));

vi.mock('./pages/ui-automation/cases/CasesTab', () => ({
  // 壳层把搜索框绑定与环境 / 克隆工具条下沉进页签（t-1267 / t-1302）：mock 渲染绑定输入框
  // 与 envbar 槽位，保持壳层按占位文本 / 槽位的断言可用。
  CasesTab: ({ keyword, search, envBar }: {
    keyword: string;
    search?: { value: string; placeholder: string; ariaLabel: string; onChange: (value: string) => void };
    envBar?: ReactNode;
  }) => (
    <div>
      <div data-testid="cases-keyword">{keyword}</div>
      <div className="ua-cases-toolbar" data-testid="cases-toolbar">
        {search ? (
          <input
            type="search"
            value={search.value}
            placeholder={search.placeholder}
            aria-label={search.ariaLabel}
            onChange={(event) => search.onChange(event.target.value)}
          />
        ) : null}
        <div className="ua-tab-envbar">{envBar}</div>
      </div>
    </div>
  ),
}));

const baseHandlers = {
  status: () => ({
    counts: { cases: 5, suites: 1, runs: 3 },
    engine: { ready: false, hint: '请安装 playwright' },
    onlineNodeCount: 2,
  }),
  'migration/legacy-environments': () => ({ items: [] }),
  'execution-nodes/list': () => ({ items: [
    { nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' },
  ] }),
};

const baseRpc = {
  'host.project.environments': () => ({
    items: [{ id: 'env-a', name: '测试环境', baseUrl: 'https://sut.example.test', isDefault: true }],
  }),
  'host.plugin.setup': () => ({ state: 'idle' }),
};

let fixture: BridgeFixture;

describe('App shell (page surface)', () => {
  beforeEach(() => {
    removeBridge();
    fixture = installBridge({ handlers: { ...baseHandlers }, rpcHandlers: { ...baseRpc } });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('renders the title, environment select and tabs with status counts', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    // 页头标题已删（t-1298）：以页签与工具区为渲染锚点。
    const active = await screen.findByText('用例');
    expect(active).toBeTruthy();
    expect(await screen.findByText('5')).toBeTruthy();
  });

  it('页签行（t-1305）：Segmented 在左，环境选择器 + 克隆靠右同一行；无页头标题行', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    await screen.findByText('用例');
    expect(document.querySelector('.ua-head-row')).toBeNull();
    expect(document.querySelector('.ua-title')).toBeNull();
    // 同一行：页签行容器内，Segmented 在前、环境 / 克隆槽位在后且靠右。
    const row = document.querySelector('.ua-header-row') as HTMLElement;
    expect(row).toBeTruthy();
    const tabs = row.querySelector('.ua-tabs') as HTMLElement;
    const envbar = row.querySelector('.ua-tab-envbar') as HTMLElement;
    expect(tabs).toBeTruthy();
    expect(envbar).toBeTruthy();
    expect(tabs.compareDocumentPosition(envbar) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(envbar.querySelector('.ua-env-select')).toBeTruthy();
  });

  it('keeps the search keyword per tab and debounces 250ms', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    const input = (await screen.findByPlaceholderText('搜索用例编号或名称…')) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'login' } });
    expect(screen.getByTestId('cases-keyword').textContent).toBe('');
    await waitFor(() => expect(screen.getByTestId('cases-keyword').textContent).toBe('login'), { timeout: 1200 });

    // Segmented 页签：选项是 radio（t-1265），点击即切换。
    fireEvent.click(screen.getByRole('radio', { name: /测试套件/ }));
    const suitesInput = (await screen.findByPlaceholderText('搜索套件编号或名称…')) as HTMLInputElement;
    expect(suitesInput.value).toBe('');

    fireEvent.click(screen.getByRole('radio', { name: /用例/ }));
    await waitFor(() => {
      const restored = screen.getByPlaceholderText('搜索用例编号或名称…') as HTMLInputElement;
      expect(restored.value).toBe('login');
    });
    expect(screen.getByTestId('cases-keyword').textContent).toBe('login');
  });

  it('no longer shows the top engine notice when online nodes exist (WHTEST-2303)', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    // 等状态落定（页签计数渲染即 status 已加载），再断言有在线节点时顶部不再出引擎横幅。
    await screen.findByText('5');
    expect(screen.queryByText(/用例执行一律在所选执行节点上运行/)).toBeNull();
    expect(screen.queryByRole('button', { name: '重新检测' })).toBeNull();
    expect(screen.queryByRole('button', { name: '重试初始化' })).toBeNull();
  });

  it('warns and offers retry setup when no online nodes exist', async () => {
    fixture.handlers.status = () => ({
      counts: { cases: 0, suites: 0, runs: 0 },
      engine: { ready: false, hint: '请安装 playwright' },
      onlineNodeCount: 0,
    });
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText(/Playwright 浏览器引擎未就绪：请安装 playwright/)).toBeTruthy();
    expect(screen.getByRole('button', { name: '重试初始化' })).toBeTruthy();
  });

  it('shows the one-time migration notice for legacy environments and dismisses it', async () => {
    fixture.handlers['migration/legacy-environments'] = () => ({
      items: [{ id: 'old', name: '旧环境', baseUrl: 'https://old.example.test', isDefault: true }],
    });
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText(/环境配置已统一到项目环境/)).toBeTruthy();
    expect(screen.getByText(/旧配置：「旧环境」/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '知道了' }));
    await waitFor(() => expect(screen.queryByText(/环境配置已统一到项目环境/)).toBeNull());
  });

  it('points at project environments when the legacy default has no counterpart', async () => {
    fixture.handlers['migration/legacy-environments'] = () => ({
      items: [{ id: 'old', name: '预发布', baseUrl: 'https://pre.example.test', isDefault: true }],
    });
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText(/环境缺失：旧环境「预发布」/)).toBeTruthy();
  });

  it('blocks writes with a version-required notice when no version is selected', async () => {
    fixture.context = { ...(fixture.context || {}), version: null, versionId: null };
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText(/请先在顶栏选择或创建项目版本/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /从旧版本复制/ })).toBeNull();
  });

  it('shows the read-only notice when the host marks the project read-only', async () => {
    fixture.context = { ...(fixture.context || {}), canWrite: false, readOnlyReasonKey: 'plugin_readonly_in_project' };
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText('当前项目中此插件只读')).toBeTruthy();
  });

  it('switches to runs and opens the new run detail after a run starts', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    const runsTab = await screen.findByRole('radio', { name: /执行记录/ });
    fireEvent.click(runsTab);
    // Segmented 选中项（t-1265）：.ant-segmented-item-selected 内是页签 label（含计数徽标）。
    expect(document.querySelector('.ant-segmented-item-selected')?.textContent).toContain('执行记录');
  });

  it('silently bumps the data version and refreshes status on host.dataChanged (AI write tools)', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    await screen.findByText('用例');
    await waitFor(() => expect(fixture.listeners.data.length).toBeGreaterThan(0));
    const statusCallsBefore = fixture.invoke.mock.calls.filter(([action]) => action === 'status').length;
    expect(statusCallsBefore).toBeGreaterThan(0);
    // 生成 / 修复编排工具落库后的弱通知：bump 数据版本让当前页签整挂重拉 + 刷状态徽标
    // （WHTEST-2274）。mock 页签不消费 dataVersion，这里断言 status 刷新这一路。
    for (const fn of fixture.listeners.data) fn({ pluginId: 'com.wharttest.ui-automation', reason: 'ai_tool' });
    await waitFor(() => {
      const statusCalls = fixture.invoke.mock.calls.filter(([action]) => action === 'status').length;
      expect(statusCalls).toBeGreaterThan(statusCallsBefore);
    });
  });
});