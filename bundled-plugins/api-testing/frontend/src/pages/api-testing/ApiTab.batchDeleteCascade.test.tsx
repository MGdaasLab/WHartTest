/**
 * 回归（WHTEST-2427）：批量删除勾接口时，名下接口用例随接口一并删除（apis/delete 级联），
 * 树上要同步勾选展示，取消接口勾选一并回落；删除载荷里显式勾过的名下用例
 * 不再重复发 tests/delete。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { ApiTab } from './ApiTab';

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

// versionScope 'current' + version.id 非空 → hasVersion() 为真，删除入口可用。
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

const apiRows = [
  { id: 'api-1', name: '登录接口', method: 'GET', path: '/login' },
  { id: 'api-2', name: '登出接口', method: 'POST', path: '/logout' },
];

const caseRows = [
  { id: 'c-1', name: '登录成功', apiId: 'api-1' },
  { id: 'c-2', name: '登录失败', apiId: 'api-1' },
];

function mount(node: React.ReactElement): void {
  render(
    <HostProvider>
      <EnvsProvider>
        <AntdApp>{node}</AntdApp>
      </EnvsProvider>
    </HostProvider>,
  );
}

/** 按行内标题文本找树行的勾选框。 */
function rowCheckbox(text: string): HTMLElement {
  const row = [...document.querySelectorAll('.ant-tree-treenode')].find((n) =>
    n.textContent?.includes(text),
  );
  if (!row) throw new Error(`树行未找到：${text}`);
  const box = row.querySelector('.ant-tree-checkbox');
  if (!box) throw new Error(`树行无勾选框：${text}`);
  return box as HTMLElement;
}

function checkedCount(): number {
  return document.querySelectorAll('.ant-tree-checkbox-checked').length;
}

describe('ApiTab 批量删除：勾接口级联带出名下用例（WHTEST-2427）', () => {
  beforeAll(() => {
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
    invokeHandler = (action, _method, payload) => {
      if (action === 'apis/list') return { items: apiRows, modules: [], total: apiRows.length };
      if (action === 'tests/list') {
        return payload?.apiId === 'api-1' ? { items: caseRows, total: caseRows.length } : { items: [], total: 0 };
      }
      if (action === 'apis/delete') {
        return { deleted: 1, ids: ['api-1'], removedCases: 2, removedFromScenarios: [] };
      }
      return { ok: true };
    };
  });

  it('勾接口时名下用例同步勾选并随接口删除，载荷不重复发 tests/delete', async () => {
    const afterWrite = vi.fn();
    mount(<ApiTab active revision={0} scopeKey="p-1|current|v-1" status={null} afterWrite={afterWrite} openClone={vi.fn()} />);
    await waitFor(() => expect(screen.getByText('无目录')).toBeTruthy());

    // 展开无目录分组露出接口行。
    const groupSwitcher = [...document.querySelectorAll('.ant-tree-treenode')]
      .find((n) => n.textContent?.includes('无目录'))
      ?.querySelector('.ant-tree-switcher');
    if (!groupSwitcher) throw new Error('分组行无展开开关');
    fireEvent.click(groupSwitcher);
    await waitFor(() => expect(screen.getByText('登录接口')).toBeTruthy());

    // 进入批量删除模式，展开接口加载名下用例。
    const moreBtn = document.querySelector('.at-side-head button[aria-label="更多操作"]');
    if (!moreBtn) throw new Error('侧栏「更多操作」按钮未找到');
    fireEvent.click(moreBtn);
    fireEvent.click(screen.getByText('批量删除'));
    await waitFor(() => expect(screen.getByText(/已选/)).toBeTruthy());

    const apiSwitcher = [...document.querySelectorAll('.ant-tree-treenode')]
      .find((n) => n.textContent?.includes('登录接口'))
      ?.querySelector('.ant-tree-switcher');
    if (!apiSwitcher) throw new Error('接口行无展开开关');
    fireEvent.click(apiSwitcher);
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    expect(checkedCount()).toBe(0);

    // 先显式勾一条用例，再勾接口：接口名下的两条用例都应显示为勾选。
    fireEvent.click(rowCheckbox('登录成功'));
    expect(checkedCount()).toBe(1);
    fireEvent.click(rowCheckbox('登录接口'));
    expect(checkedCount()).toBe(3);

    // 取消接口勾选：名下用例一并回落（显式勾过的那条保留）。
    fireEvent.click(rowCheckbox('登录接口'));
    expect(checkedCount()).toBe(1);
    fireEvent.click(rowCheckbox('登录接口'));
    expect(checkedCount()).toBe(3);

    // 确认删除：只发 apis/delete，名下用例不再重复发 tests/delete。
    fireEvent.click(screen.getByRole('button', { name: /删\s*除\s*所\s*选/ }));
    const confirm = [...screen.getAllByRole('button', { name: /删\s*除/ })].find((button) =>
      button.closest('.ant-modal'),
    );
    if (!confirm) throw new Error('确认框确认按钮未找到');
    fireEvent.click(confirm);

    await waitFor(() =>
      expect(bridge.invoke).toHaveBeenCalledWith(
        'apis/delete',
        'POST',
        expect.objectContaining({ ids: ['api-1'] }),
      ),
    );
    const deletes = bridge.invoke.mock.calls.filter(([action]) => action === 'tests/delete');
    expect(deletes).toEqual([]);
    await waitFor(() => expect(afterWrite).toHaveBeenCalledWith('apis'));
  });
});
