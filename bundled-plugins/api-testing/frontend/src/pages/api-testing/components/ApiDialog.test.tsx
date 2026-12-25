/**
 * 新建 / 编辑接口弹窗的行为钉子（WHTEST-1569）：目录字段是下拉选择——
 * 选项 = 无目录 + 现有目录全集 + 「新建目录…」（选中后出内联输入框、空名标红不发请求、
 * 名字按目录路径归一），新建默认无目录，编辑回显接口现有目录并原样保存。
 * 服务端用桩模拟：apis/get / apis/create / apis/update 只记调用与回包。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../../api';
import { HostProvider } from '../../../hooks/useHost';
import { ApiDialog } from './ApiDialog';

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

let calls: { action: string; method: 'GET' | 'POST'; payload: Record<string, unknown> }[] = [];
let apiDetail: Record<string, unknown> | null = null;
const ctxListeners: Array<(ctx: Record<string, unknown>) => void> = [];

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => (method === 'host.context' ? Promise.resolve({ ...BASE_CTX }) : Promise.resolve({}))),
  invoke: vi.fn(async (action: string, method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    calls.push({ action, method, payload });
    if (action === 'apis/get') return Promise.resolve({ item: apiDetail ? { ...apiDetail } : null });
    if (action === 'apis/create' || action === 'apis/update') {
      return Promise.resolve({ item: { id: 'api-new', ...payload } });
    }
    return Promise.reject(new Error(`unexpected action ${action}`));
  }),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn((cb: (ctx: Record<string, unknown>) => void) => {
    ctxListeners.push(cb);
    return () => undefined;
  }),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

const flush = async (times = 2) => {
  for (let i = 0; i < times; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
};

function Harness(props: { apiId?: string; paths?: string[]; prefillModule?: string }) {
  return (
    <HostProvider>
      <AntdApp>
        <ApiDialog
          open
          apiId={props.apiId || ''}
          prefillModule={props.prefillModule}
          paths={props.paths || []}
          onClose={() => undefined}
          onSaved={() => undefined}
        />
      </AntdApp>
    </HostProvider>
  );
}

const createCalls = () => calls.filter((call) => call.action === 'apis/create');

/** 目录下拉：mousedown 挂在 .ant-select 根元素上（antd v6 @rc-component/select）。 */
async function openDirDropdown() {
  const input = document.getElementById('at-api-module');
  expect(input).toBeTruthy();
  fireEvent.mouseDown(input!.closest('.ant-select') as HTMLElement);
  await waitFor(() => expect(document.querySelectorAll('.ant-select-item-option').length).toBeGreaterThan(0));
}

function optionEl(label: string): HTMLElement {
  const rows = Array.from(document.querySelectorAll('.ant-select-item-option'));
  const hit = rows.find((row) => row.querySelector('.ant-select-item-option-content')?.textContent === label);
  expect(hit).toBeTruthy();
  return hit as HTMLElement;
}

function fillIdentity(name: string, path: string) {
  fireEvent.change(document.getElementById('at-api-name') as HTMLInputElement, { target: { value: name } });
  fireEvent.change(document.getElementById('at-api-path') as HTMLInputElement, { target: { value: path } });
}

async function save() {
  fireEvent.click(screenBySave());
  await flush();
}

function screenBySave(): HTMLElement {
  const buttons = Array.from(document.querySelectorAll('button'));
  const hit = buttons.find((btn) => /保\s*存/.test(btn.textContent || ''));
  expect(hit).toBeTruthy();
  return hit as HTMLElement;
}

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  calls = [];
  apiDetail = null;
  ctxListeners.length = 0;
});

describe('ApiDialog directory dropdown (WHTEST-1569)', () => {
  it('a new API defaults to no directory and saves an empty module', async () => {
    render(<Harness paths={['认证登录']} />);
    await flush(3);
    const selectRoot = (document.getElementById('at-api-module')!.closest('.ant-select') as HTMLElement);
    expect(selectRoot.textContent).toContain('无目录');
    fillIdentity('登录接口', '/api/login');
    await save();
    expect(createCalls()).toHaveLength(1);
    expect(createCalls()[0].payload).toMatchObject({ name: '登录接口', method: 'GET', path: '/api/login', module: '' });
  });

  it('lists existing directories plus the new-directory option and saves the picked path', async () => {
    render(<Harness paths={['认证登录', '系统管理/用户组']} />);
    await flush(3);
    await openDirDropdown();
    const labels = Array.from(document.querySelectorAll('.ant-select-item-option-content')).map(
      (node) => node.textContent,
    );
    expect(labels).toEqual(['无目录', '认证登录', '系统管理/用户组', '新建目录…']);
    fireEvent.click(optionEl('系统管理/用户组'));
    fillIdentity('新建用户组', '/api/user-group/add');
    await save();
    expect(createCalls()).toHaveLength(1);
    expect(createCalls()[0].payload).toMatchObject({ module: '系统管理/用户组' });
  });

  it('「新建目录…」reveals an inline input; an empty name blocks the save, a filled one is normalized', async () => {
    render(<Harness paths={['认证登录']} />);
    await flush(3);
    await openDirDropdown();
    fireEvent.click(optionEl('新建目录…'));
    const newInput = (await waitFor(() => {
      const el = document.getElementById('at-api-module-new') as HTMLInputElement | null;
      expect(el).toBeTruthy();
      return el!;
    })) as HTMLInputElement;
    // 空名字拦截：请求不发、输入框标红。
    fillIdentity('登录接口', '/api/login');
    await save();
    expect(createCalls()).toHaveLength(0);
    expect(newInput.className).toContain('ant-input-status-error');
    // 名字按目录路径归一（去空白、斜杠分段）。
    fireEvent.change(newInput, { target: { value: ' 用户中心 / 登录 ' } });
    await save();
    expect(createCalls()).toHaveLength(1);
    expect(createCalls()[0].payload).toMatchObject({ module: '用户中心/登录' });
  });

  it('editing shows the API current directory and keeps it on save', async () => {
    apiDetail = {
      id: 'api-1',
      code: 'API-0001',
      name: '账号密码登录',
      method: 'POST',
      path: '/api/auth/login',
      module: '认证登录',
      status: 'untested',
      source: 'manual',
      updatedAt: '2026-12-19T00:00:00.000Z',
    };
    render(<Harness apiId="api-1" paths={['认证登录']} />);
    await waitFor(() => {
      const selectRoot = document.getElementById('at-api-module')!.closest('.ant-select') as HTMLElement;
      expect(selectRoot.textContent).toContain('认证登录');
    });
    fireEvent.change(document.getElementById('at-api-name') as HTMLInputElement, { target: { value: '账号密码登录（改）' } });
    await save();
    const updates = calls.filter((call) => call.action === 'apis/update');
    expect(updates).toHaveLength(1);
    expect(updates[0].payload).toMatchObject({ id: 'api-1', module: '认证登录' });
  });
});
