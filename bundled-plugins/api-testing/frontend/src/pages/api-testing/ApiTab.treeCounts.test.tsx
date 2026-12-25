/**
 * 回归（WHTEST-2510）：接口页左侧树的计数徽标是接口用例数——目录行 = 子树内接口用例数，
 * 接口行尾 = 名下接口用例数（无目录组同样求和）。数据取自 `apis/list` 每行的 `itemCount`，
 * 不依赖展开接口；搜索态只数命中的接口；数据变更后随重新取数刷新。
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

/** apis/list 的行：itemCount = 名下接口用例数；api-4 模拟不带 itemCount 的行。 */
let apiRows: Record<string, unknown>[];
const seedRows = (): Record<string, unknown>[] => [
  { id: 'api-1', name: '登录接口', method: 'POST', path: '/login', module: '账号/登录', itemCount: 2 },
  { id: 'api-2', name: '登出接口', method: 'POST', path: '/logout', module: '账号/登录', itemCount: 0 },
  { id: 'api-3', name: '用户列表', method: 'GET', path: '/users', module: '账号', itemCount: 3 },
  { id: 'api-4', name: '旧接口', method: 'GET', path: '/legacy', module: '账号' },
  { id: 'api-5', name: '健康检查', method: 'GET', path: '/health', itemCount: 1 },
];

type TreeRowKind = 'dir' | 'api' | 'case';

/** 按行类型与名称文本定位树行（目录行显示的是目录名，无目录组显示「无目录」）。 */
function row(kind: TreeRowKind, text: string): HTMLElement {
  const hit = [...document.querySelectorAll<HTMLElement>(`.ant-tree-treenode .at-tree-row--${kind}`)].find(
    (node) => node.querySelector('.at-tree-name')?.textContent === text,
  );
  if (!hit) {
    // 失败信息带上当前已渲染的行，读日志就能分清「没渲染」与「渲染了但文本不同」。
    const shown = [...document.querySelectorAll('.ant-tree-treenode .at-tree-name')]
      .map((node) => node.textContent)
      .join(' | ');
    throw new Error(`树行未找到：${kind} ${text}；当前行：[${shown}]`);
  }
  return hit;
}

function badge(kind: TreeRowKind, text: string): string | null {
  return row(kind, text).querySelector('.at-tree-count')?.textContent ?? null;
}

/**
 * 点目录行标题展开（与点箭头同一结果）。不连着点箭头：树组件在展开动画进行中会忽略再次点箭头
 * （`listChanging` 守卫），而 jsdom 没有 transitionend，动画要等 antd 默认的 500ms
 * motionDeadline 才结束——两次点击挨得近时第二次就静默落空。行标题走 onSelect，不受影响。
 */
function openDir(text: string): void {
  const title = row('dir', text)
    .closest('.ant-tree-treenode')
    ?.querySelector('.ant-tree-node-content-wrapper');
  if (!title) throw new Error(`目录行无标题：${text}`);
  fireEvent.click(title);
}

const tree = (revision: number) => (
  <HostProvider>
    <EnvsProvider>
      <AntdApp>
        <ApiTab active revision={revision} scopeKey="p-1|current|v-1" status={null} afterWrite={vi.fn()} openClone={vi.fn()} />
      </AntdApp>
    </EnvsProvider>
  </HostProvider>
);

describe('ApiTab 接口树计数 = 接口用例数（WHTEST-2510）', () => {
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
    apiRows = seedRows();
    rpcHandler = (method) => (method === 'host.context' ? hostContext : {});
    invokeHandler = (action, _method, payload) => {
      if (action === 'apis/list') {
        // 与服务端同口径：搜索只回命中的接口，注册表里的空目录不参与。
        const keyword = String(payload?.keyword || '');
        const items = keyword ? apiRows.filter((item) => String(item.name).includes(keyword)) : apiRows;
        return { items, modules: keyword ? [] : ['账号/登录', '账号', '空目录'], total: items.length };
      }
      if (action === 'tests/list') return { items: [], total: 0 };
      return { ok: true };
    };
  });

  it('目录徽标是子树内用例数、接口行尾是名下用例数，不依赖展开', async () => {
    render(tree(0));
    await waitFor(() => expect(badge('dir', '账号')).toBe('5'), { timeout: 4000 });
    // 目录行：子树内各接口的用例数之和；空目录与无目录组同一口径。
    expect(badge('dir', '空目录')).toBe('0');
    expect(badge('dir', '无目录')).toBe('1');
    expect(row('dir', '账号').querySelector('.at-tree-count')?.getAttribute('title')).toBe('接口用例数');

    openDir('账号');
    await waitFor(() => expect(badge('api', '用户列表')).toBe('3'), { timeout: 4000 });
    expect(badge('dir', '登录')).toBe('2');
    openDir('登录');
    await waitFor(() => expect(badge('api', '登录接口')).toBe('2'), { timeout: 4000 });
    // 没有用例的接口显示 0；不带 itemCount 的行同样按 0。
    expect(badge('api', '登出接口')).toBe('0');
    expect(badge('api', '旧接口')).toBe('0');
    expect(row('api', '登录接口').querySelector('.at-tree-count')?.getAttribute('title')).toBe('接口用例数');
    // 用例行没有徽标，计数不靠展开接口取用例。
    expect(document.querySelector('.at-tree-row--case .at-tree-count')).toBeNull();
    expect(bridge.invoke.mock.calls.filter(([action]) => action === 'tests/list')).toEqual([]);
  });

  it('搜索态只数命中的接口；数据变更后随重新取数刷新', async () => {
    const view = render(tree(0));
    await waitFor(() => expect(badge('dir', '账号')).toBe('5'), { timeout: 4000 });

    fireEvent.change(screen.getByPlaceholderText('搜索接口名称或地址'), { target: { value: '登录' } });
    await waitFor(() => expect(badge('api', '登录接口')).toBe('2'), { timeout: 4000 });
    // 命中的只有「登录接口」（登出接口不命中）：目录徽标随之只数它，空目录不再出现。
    expect(badge('dir', '账号')).toBe('2');
    expect(badge('dir', '登录')).toBe('2');
    expect(document.body.textContent).not.toContain('空目录');

    fireEvent.change(screen.getByPlaceholderText('搜索接口名称或地址'), { target: { value: '' } });
    await waitFor(() => expect(badge('dir', '账号')).toBe('5'), { timeout: 4000 });
    // 用例增删后页面 revision 递增 → 重新取 apis/list，徽标跟着新计数走。
    apiRows[0] = { ...apiRows[0], itemCount: 4 };
    view.rerender(tree(1));
    await waitFor(() => expect(badge('dir', '账号')).toBe('7'), { timeout: 4000 });
  });
});
