/**
 * 测试套件「新建 / 编辑」弹窗的挑选树钉子（WHTEST-2357）：接口用例列从平铺复选框换成
 * 「目录 → 接口 → 用例」勾选树——目录默认收起（WHTEST-2383）、勾目录级联整棵子树、点用例行等价勾选、
 * 页脚计数与 suites/create 载荷跟勾选集合同步；场景用例数据上没有目录维度，保持平铺列表。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { SuitesTab } from './SuitesTab';

// jsdom 里 document.hidden 默认 true 会走 10 秒慢档轮询，钉成可见。
beforeAll(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
});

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

interface CaseRow {
  id: string;
  name: string;
  module?: string;
  apiId?: string | null;
  apiName?: string;
  method?: string;
  path?: string;
}

let testItems: CaseRow[] = [];
let testModules: string[] = [];
const created: Record<string, unknown>[] = [];

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => {
    if (method === 'host.context') return Promise.resolve(BASE_CTX);
    return Promise.resolve({});
  }),
  invoke: vi.fn(async (action: string, _method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    if (action === 'suites/list') return { items: [], total: 0 };
    if (action === 'scenarios/list') return { items: [], total: 0 };
    if (action === 'tests/list') {
      const keyword = String(payload.keyword ?? '');
      const items = keyword
        ? testItems.filter((row) => row.name.toLowerCase().includes(keyword.toLowerCase()))
        : testItems;
      return { items, modules: testModules, total: items.length };
    }
    if (action === 'suites/create') {
      created.push(payload);
      return { item: { id: 's1', code: 'SU-0001', ...payload } };
    }
    return {};
  }),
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

function Harness() {
  return (
    <HostProvider>
      <EnvsProvider>
        <AntdApp>
          <SuitesTab active revision={0} scopeKey="p1" status={null} afterWrite={() => undefined} openClone={() => undefined} />
        </AntdApp>
      </EnvsProvider>
    </HostProvider>
  );
}

const openCreate = async () => {
  render(<Harness />);
  // 页签标题已隐藏，不再拿「测试套件」当就绪信号：等宿主上下文到达、「新建套件」可点再点。
  const create = (await screen.findAllByText('新建套件'))[0].closest('button') as HTMLButtonElement;
  await waitFor(() => expect(create.disabled).toBe(false));
  fireEvent.click(create);
  await screen.findByText('接口用例');
};

const checkboxOf = (label: string): HTMLElement => {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  return node.querySelector('[role=checkbox]') as HTMLElement;
};

// 目录默认收起（WHTEST-2383）：按目录 / 接口子组名找行内切换箭头，展开后下一层行才可见。
const switcherOf = (label: string): HTMLElement => {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  const sw = node.querySelector('.ant-tree-switcher') as HTMLElement;
  expect(sw, `${label} 行应有展开箭头`).toBeTruthy();
  return sw;
};

const footPicked = () => screen.getByText(/^接口用例 \d+ · 场景用例 \d+$/).textContent;

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  created.length = 0;
  testItems = [
    { id: 'c1', name: '登录成功', module: '登录', apiId: 'a1', apiName: '登录接口', method: 'POST', path: '/login' },
    { id: 'c2', name: '登出', module: '登录', apiId: 'a1', apiName: '登录接口', method: 'POST', path: '/logout' },
    { id: 'c3', name: '建看板', module: '看板', apiId: 'a2', apiName: '看板接口', method: 'PUT', path: '/boards' },
  ];
  testModules = ['登录', '看板'];
});

describe('the suite dialog case pick tree (WHTEST-2357)', () => {
  it('directories default collapsed; expanding then checking one cascades its cases and save carries the ids', async () => {
    await openCreate();
    // 默认收起：只有目录行可见，用例行先不出现。
    expect(screen.getByText('登录')).toBeTruthy();
    expect(screen.getByText('看板')).toBeTruthy();
    expect(screen.queryByText('登录成功')).toBeNull();
    expect(screen.queryByText('建看板')).toBeNull();
    // 展开目录与接口子组：用例行才可见。
    fireEvent.click(switcherOf('登录'));
    fireEvent.click(switcherOf('登录接口'));
    fireEvent.click(switcherOf('看板'));
    fireEvent.click(switcherOf('看板接口'));
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    expect(screen.getByText('建看板')).toBeTruthy();
    expect(footPicked()).toBe('接口用例 0 · 场景用例 0');
    // 勾目录=勾整棵子树：登录目录下 2 条。
    fireEvent.click(checkboxOf('登录'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 2 · 场景用例 0'));
    // 再勾另一目录：累计 3 条。
    fireEvent.click(checkboxOf('看板'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 3 · 场景用例 0'));
    // 反勾目录整组回退。
    fireEvent.click(checkboxOf('登录'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 1 · 场景用例 0'));
    // 保存载荷只带剩余勾选（c3）。
    fireEvent.change(screen.getByLabelText('套件名称'), { target: { value: '冒烟套件' } });
    fireEvent.click(screen.getByText('保 存'));
    await waitFor(() => expect(created.length).toBe(1));
    expect(created[0].itemIds).toEqual(['c3']);
    expect(created[0].scenarioIds).toEqual([]);
  });

  it('clicking a case row toggles just that row (point = check)', async () => {
    await openCreate();
    fireEvent.click(switcherOf('登录'));
    fireEvent.click(switcherOf('登录接口'));
    await screen.findByText('登录成功');
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 1 · 场景用例 0'));
    fireEvent.click(screen.getByText('登出'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 2 · 场景用例 0'));
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(footPicked()).toBe('接口用例 1 · 场景用例 0'));
    expect(created.length).toBe(0);
  });

  it('searching keeps the tree form: only matching rows and their directories stay', async () => {
    await openCreate();
    // 先展开两棵分支（显式展开记录在树外集合里，搜索态全展开、清词后恢复收起口径）。
    fireEvent.click(switcherOf('登录'));
    fireEvent.click(switcherOf('登录接口'));
    fireEvent.click(switcherOf('看板'));
    fireEvent.click(switcherOf('看板接口'));
    await screen.findByText('建看板');
    fireEvent.change(screen.getByPlaceholderText('搜索接口用例'), { target: { value: '看板' } });
    // 服务端 keyword 过滤（桩同步过滤）：登录目录整体消失，无目录组不出现。
    await waitFor(() => expect(screen.queryByText('登录成功')).toBeNull());
    expect(screen.queryByText('登录')).toBeNull();
    expect(screen.getByText('建看板')).toBeTruthy();
    // 搜索态勾选不误伤视图外的已选用例：先选再搜，勾选集合保留。
    fireEvent.click(screen.getByText('建看板'));
    fireEvent.change(screen.getByPlaceholderText('搜索接口用例'), { target: { value: '' } });
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    expect(footPicked()).toBe('接口用例 1 · 场景用例 0');
  });
});
