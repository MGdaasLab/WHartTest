/**
 * PickApiDialog 的行为钉子（WHTEST-2357）：新建接口用例前的接口选择从平铺下拉换成
 * 目录树——目录默认收起（WHTEST-2383，与 AI 生成弹窗同口径）、点接口行选中并出预览、点目录行
 * 不选中（展开走箭头）、确认按钮才回传归属；搜索框按 AppTree 内置过滤收窄可见行。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../../../api';
import { HostProvider } from '../../../../hooks/useHost';
import { PickApiDialog } from '../ApiTreeDialogs';
import type { ApiRow } from '../apiTreeModel';

// jsdom 里 document.hidden 默认 true 会走 10 秒慢档轮询，钉成可见。
beforeAll(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
});

const apis: ApiRow[] = [
  { id: 'a1', name: '登录', method: 'POST', path: '/auth/login', module: '用户' },
  { id: 'a2', name: '登出', method: 'DELETE', path: '/auth/logout', module: '用户' },
  { id: 'a3', name: '创建看板', method: 'PUT', path: '/boards', module: '' },
];

const BASE_CTX = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p1', name: '项目一' },
  versions: [{ id: 'A', name: 'A', status: 'in_progress' }],
  version: { id: 'A', name: 'A' },
  versionScope: 'all',
};

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => {
    if (method === 'host.context') return Promise.resolve(BASE_CTX);
    return Promise.resolve({});
  }),
  invoke: vi.fn(() => Promise.resolve({})),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  openChat: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

function Harness({ onPick }: { onPick: (apiId: string) => void }) {
  return (
    <HostProvider>
      <AntdApp>
        <PickApiDialog open apis={apis} onClose={() => undefined} onPick={onPick} />
      </AntdApp>
    </HostProvider>
  );
}

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
});

// jsdom 里 Modal 的 zoom 运动 phases 让 getByRole 把 footer 按钮当 hidden 排除
// （AiDialog 套件同坑）；antd 两字按钮会自动插空格（确 定），按文本找再回溯按钮元素。
const confirmButton = () => screen.getByText('确 定').closest('button') as HTMLButtonElement;

// 目录默认收起（WHTEST-2383）：按目录名找行内切换箭头，展开后接口行才可见。
const dirSwitcher = (label: string): HTMLElement => {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  const sw = node.querySelector('.ant-tree-switcher') as HTMLElement;
  expect(sw, `${label} 行应有展开箭头`).toBeTruthy();
  return sw;
};

describe('PickApiDialog (WHTEST-2357)', () => {
  it('directories default collapsed; expanding via the switcher then picking an api row hands over the id', async () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);
    // 默认收起：目录行可见、接口行不可见。
    await waitFor(() => expect(screen.getByText('用户')).toBeTruthy());
    expect(screen.queryByText('登录')).toBeNull();
    expect(screen.getByText('无目录')).toBeTruthy();
    expect(screen.queryByText('创建看板')).toBeNull();
    // 展开两个目录后接口行可见。
    fireEvent.click(dirSwitcher('用户'));
    fireEvent.click(dirSwitcher('无目录'));
    await waitFor(() => expect(screen.getByText('登录')).toBeTruthy());
    expect(screen.getByText('创建看板')).toBeTruthy();
    // 未选中时确认禁用；点接口行选中并出预览。
    expect(confirmButton()).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByText('登录'));
    await waitFor(() => expect(confirmButton()).toHaveProperty('disabled', false));
    expect(document.querySelector('.at-pick-api-preview')?.textContent).toContain('/auth/login');
    fireEvent.click(confirmButton());
    expect(onPick).toHaveBeenCalledWith('a1');
  });

  it('clicking a directory row never selects; expansion goes through the switcher arrow', async () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);
    await waitFor(() => expect(screen.getByText('用户')).toBeTruthy());
    // 默认收起，先经箭头展开。
    fireEvent.click(dirSwitcher('用户'));
    await waitFor(() => expect(screen.getByText('登出')).toBeTruthy());
    // 普通树点目录行不展开也不选中（与 AiDialog 同口径：目录行交给箭头）。
    fireEvent.click(screen.getByText('用户'));
    expect(screen.getByText('登出')).toBeTruthy();
    expect(confirmButton()).toHaveProperty('disabled', true);
    expect(onPick).not.toHaveBeenCalled();
    // 再点箭头收起子树，接口行不可见。
    fireEvent.click(dirSwitcher('用户'));
    await waitFor(() => expect(screen.queryByText('登出')).toBeNull());
    expect(confirmButton()).toHaveProperty('disabled', true);
  });

  it('the built-in search narrows visible rows to matches (with their directories)', async () => {
    const onPick = vi.fn();
    render(<Harness onPick={onPick} />);
    await waitFor(() => expect(screen.getByText('用户')).toBeTruthy());
    fireEvent.change(screen.getByPlaceholderText('搜索接口名称或地址'), { target: { value: '看板' } });
    await waitFor(() => expect(screen.queryByText('登录')).toBeNull());
    expect(screen.getByText('创建看板')).toBeTruthy();
    fireEvent.click(screen.getByText('创建看板'));
    fireEvent.click(confirmButton());
    expect(onPick).toHaveBeenCalledWith('a3');
  });
});
