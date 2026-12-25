/**
 * 请求体格式切换回归（WHTEST-2120）：json → none → json 来回切换不能丢失已填写的请求体与 Content-Type。
 * 文档页签类型下拉回归（WHTEST-2095）：参数 / 字段类型从手输改为下拉选择，导入的历史值照常回显。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { HostProvider } from '../../../../hooks/useHost';
import type { RequestPayload } from '../../../../types';
import { normalizePayload } from './rules';
import type { ApiDoc } from './types';
import { RequestEditor } from './RequestEditor';

const HOST_CONTEXT = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p-1', name: '项目一' },
  versions: [{ id: 'v-1', name: 'V1', status: 'in_progress' }],
  version: { id: 'v-1', name: 'V1' },
  versionScope: 'all',
};

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => Promise.resolve(method === 'host.context' ? HOST_CONTEXT : {})),
  invoke: vi.fn(() => Promise.resolve({})),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => HOST_CONTEXT),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

const BODY = '{"groupName": "1218测试"}';

function Harness({ initial }: { initial: RequestPayload }) {
  const [value, setValue] = useState(initial);
  return <RequestEditor value={value} onChange={setValue} />;
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe('RequestEditor body type switching', () => {
  it('keeps the body and Content-Type when toggling json -> none -> json', async () => {
    const initial = normalizePayload({
      method: 'POST',
      path: '/system/userGroup/list',
      contentType: 'application/json',
      bodyType: 'json',
      body: BODY,
    });
    render(
      <HostProvider>
        <AntdApp>
          <Harness initial={initial} />
        </AntdApp>
      </HostProvider>,
    );

    fireEvent.click(await screen.findByRole('radio', { name: 'Body' }));
    const textarea = await screen.findByRole('textbox', { name: 'Body' });
    expect((textarea as HTMLTextAreaElement).value).toBe(BODY);

    fireEvent.click(screen.getByRole('radio', { name: 'none' }));
    expect(screen.getByText('这个请求不带请求体')).toBeTruthy();

    fireEvent.click(screen.getByRole('radio', { name: 'json' }));
    const restored = await screen.findByRole('textbox', { name: 'Body' });
    expect((restored as HTMLTextAreaElement).value).toBe(BODY);
    expect((screen.getByRole('textbox', { name: 'Content-Type' }) as HTMLInputElement).value).toBe(
      'application/json',
    );
  });

  it('renders form-data text and file fields and adds a field', async () => {
    const initial = normalizePayload({
      method: 'POST',
      path: '/upload',
      bodyType: 'multipart',
      body: JSON.stringify([
        { key: 'file', type: 'file', fileId: 'fl-1', filename: 'a.txt' },
        { key: 'note', type: 'text', value: 'hi' },
      ]),
    });
    render(
      <HostProvider>
        <AntdApp>
          <Harness initial={initial} />
        </AntdApp>
      </HostProvider>,
    );

    fireEvent.click(await screen.findByRole('radio', { name: 'Body' }));
    expect(await screen.findByText('a.txt')).toBeTruthy();
    expect(screen.getByRole('button', { name: '更换' })).toBeTruthy();
    expect((screen.getByDisplayValue('hi') as HTMLInputElement).value).toBe('hi');
    fireEvent.click(screen.getByRole('button', { name: /添加字段/ }));
    const keyInputs = screen.getAllByLabelText('名称');
    fireEvent.change(keyInputs[keyInputs.length - 1], { target: { value: 'extra' } });
    expect((screen.getByDisplayValue('extra') as HTMLInputElement).value).toBe('extra');
  });
});

describe('RequestEditor docs tab type dropdown (WHTEST-2095)', () => {
  const DOCS: ApiDoc = {
    summary: '示例接口',
    description: '',
    contentType: 'application/json',
    bodyExample: '',
    params: [
      { name: 'page', in: 'query', type: 'string(date-time)', required: false, example: '', description: '' },
    ],
    bodyFields: [{ name: 'groupName', type: 'object', required: true, description: '' }],
  };

  function DocsHarness({ onDocChange }: { onDocChange: (docs: ApiDoc) => void }) {
    const [value, setValue] = useState<RequestPayload>(
      normalizePayload({ method: 'GET', path: '/demo', bodyType: 'none' }),
    );
    return <RequestEditor value={value} onChange={setValue} docs={DOCS} docEditable onDocChange={onDocChange} />;
  }

  it('renders the type column as a dropdown with the fixed vocabulary and echoes legacy values', async () => {
    // jsdom 默认 hidden=true 会让 antd 走慢档；下拉开合依赖定时器，先钉回可见。
    Object.defineProperty(document, 'hidden', { value: false, configurable: true });
    const onDocChange = vi.fn();
    render(
      <HostProvider>
        <AntdApp>
          <DocsHarness onDocChange={onDocChange} />
        </AntdApp>
      </HostProvider>,
    );

    fireEvent.click(await screen.findByRole('radio', { name: '文档' }));

    // 导入的历史值不在词表里（如 string(date-time)）也要照常回显。
    expect(await screen.findByText('string(date-time)')).toBeTruthy();

    // 四个类型下拉：参数行 + 参数空行 + 字段行 + 字段空行。
    const typeSelects = screen.getAllByLabelText('类型');
    expect(typeSelects.length).toBe(4);

    // 空行的下拉就是固定词表（无历史值、无模型分组——未传 models）。
    fireEvent.mouseDown(typeSelects[3].closest('.ant-select') as HTMLElement);
    const dropdown = await waitFor(() => {
      const el = [...document.querySelectorAll('.ant-select-dropdown')].pop();
      expect(el?.querySelectorAll('.ant-select-item-option').length).toBeGreaterThan(0);
      return el!;
    });
    const optionTexts = [...dropdown.querySelectorAll('.ant-select-item-option')].map((el) =>
      el.textContent?.trim(),
    );
    expect(optionTexts).toEqual(['string', 'integer', 'boolean', 'number', 'array', 'object', 'file']);

    // 选 integer 落到 onDocChange（bodyFields 的新空行）；清空仍允许（allowClear → ''）。
    fireEvent.click(dropdown.querySelectorAll('.ant-select-item-option')[1]);
    await waitFor(() => {
      const calls = onDocChange.mock.calls as Array<[ApiDoc]>;
      const docs = calls[calls.length - 1]?.[0];
      expect(docs?.bodyFields?.[1]?.type).toBe('integer');
    });
  });
});

describe('RequestEditor docs tab model reference (closed loop)', () => {
  const DOCS: ApiDoc = {
    summary: '',
    description: '',
    contentType: '',
    bodyExample: '',
    params: [],
    bodyFields: [{ name: 'user', type: 'object', required: true, description: '', modelId: 'mdl-user' }],
  };
  const MODELS = [
    { id: 'mdl-user', name: '用户' },
    { id: 'mdl-tag', name: '标签' },
  ];

  function ModelHarness({ onDocChange }: { onDocChange: (docs: ApiDoc) => void }) {
    const [value, setValue] = useState<RequestPayload>(
      normalizePayload({ method: 'GET', path: '/demo', bodyType: 'none' }),
    );
    return (
      <RequestEditor
        value={value}
        onChange={setValue}
        docs={DOCS}
        docEditable
        onDocChange={onDocChange}
        models={MODELS}
        modelMap={{}}
      />
    );
  }

  it('字段下拉带数据模型分组；引用行回显模型名，选模型写 modelId、选基础类型清引用', async () => {
    Object.defineProperty(document, 'hidden', { value: false, configurable: true });
    const onDocChange = vi.fn();
    render(
      <HostProvider>
        <AntdApp>
          <ModelHarness onDocChange={onDocChange} />
        </AntdApp>
      </HostProvider>,
    );

    fireEvent.click(await screen.findByRole('radio', { name: '文档' }));

    // 引用行回显：下拉显示所引模型的名称「用户」（不是 type 文本 object）。
    expect(await screen.findByText('用户')).toBeTruthy();

    // 三个类型下拉：参数空行 + 字段行 + 字段空行（params 为空但空行常驻）。字段行在第 2 个。
    const typeSelects = screen.getAllByLabelText('类型');
    expect(typeSelects.length).toBe(3);
    fireEvent.mouseDown(typeSelects[2].closest('.ant-select') as HTMLElement);
    const dropdown = await waitFor(() => {
      const el = [...document.querySelectorAll('.ant-select-dropdown')].pop();
      expect(el?.querySelectorAll('.ant-select-item-option').length).toBeGreaterThan(0);
      return el!;
    });
    const optionTexts = [...dropdown.querySelectorAll('.ant-select-item-option')].map((el) => el.textContent?.trim());
    expect(optionTexts).toEqual(['string', 'integer', 'boolean', 'number', 'array', 'object', 'file', '用户', '标签']);

    // 空行选「标签」：type 固定 object、modelId 指向所选模型。
    const tagOption = [...dropdown.querySelectorAll('.ant-select-item-option')].find(
      (el) => el.textContent?.trim() === '标签',
    );
    fireEvent.click(tagOption!);
    await waitFor(() => {
      const calls = onDocChange.mock.calls as Array<[ApiDoc]>;
      const docs = calls[calls.length - 1]?.[0];
      const row = docs?.bodyFields?.[1] as unknown as Record<string, unknown> | undefined;
      expect(row?.type).toBe('object');
      expect(row?.modelId).toBe('mdl-tag');
    });

    // 引用行换回基础类型：引用一并清掉。
    fireEvent.mouseDown(typeSelects[1].closest('.ant-select') as HTMLElement);
    const dropdown2 = await waitFor(() => {
      const el = [...document.querySelectorAll('.ant-select-dropdown')].pop();
      expect(el?.querySelectorAll('.ant-select-item-option').length).toBeGreaterThan(0);
      return el!;
    });
    const stringOption = [...dropdown2.querySelectorAll('.ant-select-item-option')].find(
      (el) => el.textContent?.trim() === 'string',
    );
    fireEvent.click(stringOption!);
    await waitFor(() => {
      const calls = onDocChange.mock.calls as Array<[ApiDoc]>;
      const docs = calls[calls.length - 1]?.[0];
      const row = docs?.bodyFields?.[0] as unknown as Record<string, unknown> | undefined;
      expect(row?.type).toBe('string');
      expect(row?.modelId).toBeUndefined();
    });
  });
});
