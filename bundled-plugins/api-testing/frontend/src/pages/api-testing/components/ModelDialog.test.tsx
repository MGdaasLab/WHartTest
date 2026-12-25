/**
 * 数据模型编辑弹窗的行为钉子（WHTEST-2402）：打开先回显 models/get 的名称 / 说明与字段表
 * （词表外的存量类型原样回显，WHTEST-2095 同款）；保存按 models/update 整体提交——名称与
 * 说明去空白、空名字段行剔除、勾选必填进 payload；同名冲突的 worker 消息原样 toast、弹窗不关。
 * 服务端用桩模拟：models/get / models/update 只记调用与回包。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../../api';
import { HostProvider } from '../../../hooks/useHost';
import { ModelDialog } from './ModelDialog';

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
let modelDetail: Record<string, unknown> | null = null;
let updateError: { code: string; message: string } | null = null;

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => (method === 'host.context' ? Promise.resolve({ ...BASE_CTX }) : Promise.resolve({}))),
  invoke: vi.fn(async (action: string, method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    calls.push({ action, method, payload });
    if (action === 'models/get') return Promise.resolve({ item: modelDetail ? { ...modelDetail } : null });
    if (action === 'models/update') {
      if (updateError) {
        return Promise.reject(Object.assign(new Error(updateError.message), { code: updateError.code }));
      }
      return Promise.resolve({ item: { id: 'mdl-1', ...payload } });
    }
    return Promise.reject(new Error(`unexpected action ${action}`));
  }),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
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

function Harness(props: { modelId?: string; onSaved?: (item: Record<string, unknown> | null) => void }) {
  return (
    <HostProvider>
      <AntdApp>
        <ModelDialog
          open
          modelId={props.modelId || 'mdl-1'}
          onClose={() => undefined}
          onSaved={props.onSaved || (() => undefined)}
        />
      </AntdApp>
    </HostProvider>
  );
}

const updateCalls = () => calls.filter((call) => call.action === 'models/update');

function inputBy(selector: string): HTMLInputElement {
  const el = document.querySelector(selector) as HTMLInputElement | null;
  expect(el, selector).toBeTruthy();
  return el as HTMLInputElement;
}

async function save() {
  const buttons = Array.from(document.querySelectorAll('button'));
  const hit = buttons.find((btn) => /保\s*存/.test(btn.textContent || ''));
  expect(hit).toBeTruthy();
  fireEvent.click(hit as HTMLElement);
  await flush();
}

// 并发全量下 jsdom 被拖慢：models/get 回显的 waitFor 放宽到 4s（默认 1s 会抖红）。
const LOAD_WAIT = { timeout: 4000 };

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  calls = [];
  modelDetail = null;
  updateError = null;
});

describe('ModelDialog (WHTEST-2402)', () => {
  it('echoes the loaded model; an off-vocabulary stored type stays readable', async () => {
    modelDetail = {
      id: 'mdl-1',
      name: 'User',
      description: '用户',
      versionId: 'A',
      fields: [
        { name: 'id', type: 'integer', required: true, description: '主键' },
        { name: 'born', type: 'string(date-time)', required: false, description: '' },
      ],
    };
    render(<Harness />);
    await waitFor(() => {
      expect((document.getElementById('at-model-name') as HTMLInputElement).value).toBe('User');
    }, LOAD_WAIT);
    expect((document.getElementById('at-model-description') as HTMLInputElement).value).toBe('用户');
    // 词表外的存量类型 string(date-time) 作为额外选项回显，行不被清空。
    const typeSelect = inputBy('[data-mfr="1"] [data-mf="type"]').closest('.ant-select') as HTMLElement;
    expect(typeSelect.textContent).toContain('string(date-time)');
  });

  it('submits trimmed name / description and field rows, dropping blank-name rows', async () => {
    modelDetail = {
      id: 'mdl-1',
      name: 'User',
      description: '用户',
      versionId: 'A',
      fields: [
        { name: 'id', type: 'integer', required: true, description: '主键' },
        { name: '', type: 'string', required: false, description: '' },
      ],
    };
    const onSaved = vi.fn();
    render(<Harness onSaved={onSaved} />);
    await waitFor(() => {
      expect((document.getElementById('at-model-name') as HTMLInputElement).value).toBe('User');
    }, LOAD_WAIT);
    // 改说明、把 id 行的必填勾掉；第二行名字为空 → 提交时剔除。
    fireEvent.change(document.getElementById('at-model-description') as HTMLInputElement, {
      target: { value: ' 用户视图 ' },
    });
    fireEvent.click(inputBy('[data-mfr="0"] [data-mf="required"]'));
    await save();
    expect(updateCalls()).toHaveLength(1);
    const payload = updateCalls()[0].payload;
    expect(payload).toMatchObject({ id: 'mdl-1', name: 'User', description: '用户视图' });
    expect((payload.fields as Record<string, unknown>[]).map((f) => f.name)).toEqual(['id']);
    expect((payload.fields as Record<string, unknown>[])[0].required).toBe(false);
    expect(onSaved).toHaveBeenCalledTimes(1);
  });

  it('keeps the dialog open and toasts the mapped copy on a name clash', async () => {
    modelDetail = {
      id: 'mdl-1',
      name: 'UserVO',
      description: '',
      versionId: 'A',
      fields: [{ name: 'id', type: 'integer', required: false, description: '' }],
    };
    updateError = { code: 'duplicate_name', message: '该版本已有同名数据模型：Tag。' };
    render(<Harness />);
    await waitFor(() => {
      expect((document.getElementById('at-model-name') as HTMLInputElement).value).toBe('UserVO');
    }, LOAD_WAIT);
    await save();
    expect(updateCalls()).toHaveLength(1);
    // 报错后弹窗仍在（保存按钮可再点）；duplicate_name 不在 VERBOSE_CODES，toast 是映射文案。
    await waitFor(() => expect(document.body.textContent).toContain('名称已存在'));
    const buttons = Array.from(document.querySelectorAll('button'));
    expect(buttons.some((btn) => /保\s*存/.test(btn.textContent || ''))).toBe(true);
  });
});
