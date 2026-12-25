/**
 * 回归（WHTEST-2361）：行内动作按钮要求菜单项自带 onClick——
 * 曾因漏挂导致执行记录 / 场景用例的操作列整列空白。这里钉住：
 * 平铺按钮渲染、「查看详情」打开详情、「删除」走确认框写 runs/delete、
 * 场景行（无关联用例，3 项走内联分支）「执行」派发 onRunScenario。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { RunsTab } from './RunsTab';
import { ScenariosTab } from './ScenariosTab';

type RpcHandler = (method: string, params?: Record<string, unknown>) => unknown;
type InvokeHandler = (
  action: string,
  method: 'GET' | 'POST',
  payload?: Record<string, unknown>,
) => unknown;

let rpcHandler: RpcHandler = () => ({});
let invokeHandler: InvokeHandler = () => ({});

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => Promise.resolve(rpcHandler(method))),
  invoke: vi.fn((action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>) =>
    Promise.resolve(invokeHandler(action, method, payload)),
  ),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(),
  reportHeight: vi.fn(),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

// versionScope 'current' + version.id 非空 → hasVersion() 为真，写入口可用。
const hostContext = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p-1', name: '演示项目' },
  versions: [{ id: 'v-1', name: 'V1', status: 'in_progress' }],
  version: { id: 'v-1', name: 'V1' },
  versionScope: 'current',
};

const runRow = {
  id: 'run-1',
  code: 'RUN-9001',
  name: '冒烟执行',
  status: 'done',
  itemCount: 1,
  scenarioCount: 0,
  environmentName: '测试环境',
  total: 1,
  passed: 1,
  failed: 0,
  error: 0,
  durationMs: 120,
  versionId: 'v-1',
  createdAt: '2026-12-20T10:00:00+08:00',
  startedAt: '2026-12-20T10:00:00+08:00',
  finishedAt: '2026-12-20T10:00:01+08:00',
};

const runGetResponse = {
  item: {
    ...runRow,
    results: [
      {
        kind: 'test',
        id: 'tc-1',
        code: 'TC-1001',
        name: '登录成功',
        status: 'passed',
        durationMs: 88,
        request: { method: 'GET', url: 'http://api.test/login', body: '', headers: {} },
        response: {
          statusCode: 200,
          statusText: 'OK',
          durationMs: 66,
          size: 128,
          body: '{"ok":true}',
          headers: {},
          truncated: false,
        },
        assertions: [
          { success: true, source: 'status', property: 'status', operator: 'eq', expected: 200, actual: 200 },
        ],
        extracts: [],
        hookLogs: [],
      },
    ],
  },
  resultsTotal: 1,
  resultsTruncated: false,
  nextResultOffset: null,
};

const baseProps = () => ({
  active: true,
  revision: 0,
  scopeKey: 'p-1|current|v-1',
  status: null,
  afterWrite: vi.fn(),
  openClone: vi.fn(),
});

function mount(node: React.ReactElement): void {
  render(
    <HostProvider>
      <EnvsProvider>
        <AntdApp>{node}</AntdApp>
      </EnvsProvider>
    </HostProvider>,
  );
}

describe('row action buttons (WHTEST-2361)', () => {
  beforeAll(() => {
    // jsdom 没有 matchMedia（antd responsive 列需要）且 hidden=true 会走慢轮询档。
    if (!window.matchMedia) {
      Object.defineProperty(window, 'matchMedia', {
        configurable: true,
        writable: true,
        value: (query: string) => ({
          matches: false,
          media: query,
          onchange: null,
          addListener: () => undefined,
          removeListener: () => undefined,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
          dispatchEvent: () => false,
        }),
      });
    }
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
  });

  beforeEach(() => {
    vi.clearAllMocks();
    resetInteropSession();
    rpcHandler = (method) => (method === 'host.context' ? hostContext : {});
    invokeHandler = (action) => {
      if (action === 'runs/list') return { items: [runRow], total: 1, page: 1 };
      if (action === 'runs/get') return runGetResponse;
      return { ok: true };
    };
  });

  it('执行记录行平铺「查看详情 / 导出报告 / 删除」，名称链接与「查看详情」都打开执行详情', async () => {
    mount(<RunsTab {...baseProps()} />);
    await waitFor(() => expect(screen.getByText('RUN-9001')).toBeTruthy());
    // 名称列主行是链接（WHTEST-2413 与 UI 自动化执行记录统一），点击同样进执行详情。
    const nameLink = document.querySelector('.at-cell-title a');
    expect(nameLink?.textContent).toBe('冒烟执行');
    expect(screen.getByRole('button', { name: '查看详情' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /导出报告/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /删\s*除/ })).toBeTruthy();

    // 状态用 antd Tag + 全局语义类；执行结果数字前有通过 / 总数迷你进度条。
    const runStatusTag = document.querySelector('.at-row .status.ant-tag');
    expect(runStatusTag?.textContent).toContain('已完成');
    const resultBar = document.querySelector('.at-ratio-bar > i') as HTMLElement | null;
    expect(resultBar?.style.width).toBe('100%');

    fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    expect(bridge.invoke).toHaveBeenCalledWith(
      'runs/get',
      'GET',
      expect.objectContaining({ id: 'run-1' }),
    );
  });

  it('执行记录「删除」弹确认框，确认后写 runs/delete', async () => {
    const afterWrite = vi.fn();
    mount(<RunsTab {...baseProps()} afterWrite={afterWrite} />);
    await waitFor(() => expect(screen.getByText('RUN-9001')).toBeTruthy());

    fireEvent.click(screen.getByRole('button', { name: /删\s*除/ }));
    await screen.findByText(/删除执行记录 RUN-9001/);
    const confirm = [...screen.getAllByRole('button', { name: /删\s*除/ })].find((button) =>
      button.closest('.ant-modal'),
    );
    if (!confirm) throw new Error('确认框确认按钮未找到');
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(bridge.invoke).toHaveBeenCalledWith(
        'runs/delete',
        'POST',
        expect.objectContaining({ runId: 'run-1' }),
      ),
    );
    await waitFor(() => expect(afterWrite).toHaveBeenCalledWith('runs'));
  });

  it('场景行（无关联用例，3 项走内联）平铺「执行 / 编辑 / 删除」，「执行」派发 onRunScenario', async () => {
    invokeHandler = (action) => {
      if (action === 'scenarios/list') {
        return {
          items: [
            { id: 's-1', code: 'SC-0001', name: '登录场景', stepCount: 2, updatedAt: '2026-12-20T10:00:00+08:00' },
          ],
          total: 1,
          page: 1,
        };
      }
      return { ok: true };
    };
    const onRunScenario = vi.fn();
    mount(<ScenariosTab {...baseProps()} onRunScenario={onRunScenario} />);
    await waitFor(() => expect(screen.getByText('登录场景')).toBeTruthy());

    expect(screen.getByRole('button', { name: /执\s*行/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /编\s*辑/ })).toBeTruthy();
    // 完整匹配「删除」：工具条还有批量入口「删除所选」（WHTEST-2443），前缀正则会命中两个。
    expect(screen.getByRole('button', { name: '删除' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /执\s*行/ }));
    expect(onRunScenario).toHaveBeenCalledWith(['s-1'], '登录场景');
  });
});
