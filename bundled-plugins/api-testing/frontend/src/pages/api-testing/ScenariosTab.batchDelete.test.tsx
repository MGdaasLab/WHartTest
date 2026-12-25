/**
 * 场景用例列表批量删除（WHTEST-2443）：勾选行 → 工具条「删除所选（n）」→ 确认框 →
 * scenarios/delete 载荷带 ids；确认后的 reload 清空勾选（选择只对当前列表快照成立）；
 * 只读（未选项目版本）不出选择列、按钮禁用，与行内删除同一写门槛。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { ScenariosTab } from './ScenariosTab';

// jsdom 里 document.hidden 默认 true 会走 10 秒慢档轮询，钉成可见。
beforeAll(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
});

interface ScenarioRow {
  id: string;
  code: string;
  name: string;
  stepCount: number;
}

let hasVersion = true;
let scenarios: ScenarioRow[] = [];
const deletes: Record<string, unknown>[] = [];

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => {
    if (method === 'host.context') {
      return Promise.resolve({
        surface: 'page',
        mode: 'light',
        language: 'zh',
        canWrite: true,
        project: { id: 'p1', name: '项目一' },
        versions: hasVersion ? [{ id: 'A', name: 'A', status: 'in_progress' }] : [],
        version: hasVersion ? { id: 'A', name: 'A' } : null,
        versionScope: 'single',
      });
    }
    return Promise.resolve({});
  }),
  invoke: vi.fn(async (action: string, _method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    if (action === 'scenarios/list') return { items: scenarios, total: scenarios.length, page: 1 };
    if (action === 'scenarios/delete') {
      deletes.push(payload);
      const ids = Array.isArray(payload.ids) ? (payload.ids as string[]) : [];
      return { deleted: ids.length, ids };
    }
    if (action === 'environments/list') return { items: [], total: 0 };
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
          <ScenariosTab active revision={0} scopeKey="p1" status={null} afterWrite={() => undefined} openClone={() => undefined} />
        </AntdApp>
      </EnvsProvider>
    </HostProvider>
  );
}

const rowCheckbox = (index: number): HTMLInputElement => {
  const boxes = document.querySelectorAll<HTMLInputElement>(
    '.ant-table-tbody .ant-table-selection-column .ant-checkbox-input',
  );
  expect(boxes.length).toBeGreaterThan(index);
  return boxes[index];
};

const dialogOf = (text: string): HTMLElement => {
  const node = screen.getByText(text).closest('.ant-modal') as HTMLElement | null;
  expect(node, '确认框应已打开').toBeTruthy();
  return node as HTMLElement;
};

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  hasVersion = true;
  deletes.length = 0;
  scenarios = [
    { id: 'sc1', code: 'SC-0001', name: '登录后登出', stepCount: 2 },
    { id: 'sc2', code: 'SC-0002', name: '下单链路', stepCount: 3 },
    { id: 'sc3', code: 'SC-0003', name: '健康检查', stepCount: 1 },
  ];
});

describe('ScenariosTab 批量删除（WHTEST-2443）', () => {
  it('勾选两行删除：载荷带 ids，reload 后勾选清空', async () => {
    render(<Harness />);
    await screen.findByText('登录后登出');

    // 初始无勾选：按钮禁用、不带计数。
    const deleteBtn = screen.getByRole('button', { name: /删除所选/ });
    expect(deleteBtn.textContent).toBe('删除所选');
    expect(deleteBtn).toHaveProperty('disabled', true);

    fireEvent.click(rowCheckbox(0));
    fireEvent.click(rowCheckbox(1));
    expect(screen.getByRole('button', { name: '删除所选（2）' })).toHaveProperty('disabled', false);

    fireEvent.click(screen.getByRole('button', { name: '删除所选（2）' }));
    // 确认框按勾选数给文案；勾选了 sc1/sc2 两行。AppDialog 两字按钮带空格（「删 除」），用正则。
    const dialog = dialogOf('删除选中的 2 个场景用例？此操作不可恢复。');
    fireEvent.click(within(dialog).getByRole('button', { name: /删\s*除/ }));

    await waitFor(() => {
      expect(deletes).toHaveLength(1);
    });
    expect(deletes[0].ids).toEqual(['sc1', 'sc2']);
    // 删除成功的 reload 落定后：勾选清空，按钮回到无计数禁用。
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /删除所选/ }).textContent).toBe('删除所选');
    });
    expect(screen.getByRole('button', { name: /删除所选/ })).toHaveProperty('disabled', true);
    expect(screen.getByText('下单链路')).toBeTruthy();
  });

  it('只读（未选项目版本）不出选择列、按钮禁用', async () => {
    hasVersion = false;
    render(<Harness />);
    await screen.findByText('登录后登出');
    expect(document.querySelectorAll('.ant-table-selection-column').length).toBe(0);
    expect(screen.getByRole('button', { name: /删除所选/ })).toHaveProperty('disabled', true);
  });
});
