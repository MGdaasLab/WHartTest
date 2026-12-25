/**
 * 测试套件列表「运行」的在途反馈（WHTEST-2555）：点「运行」到 suites/run 返回之前，被点的那一行转
 * loading、其余行的「运行」置灰并说明原因、同一时间只发一次请求；成功与失败之后都恢复。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { zh } from '../../i18n/zh';
import { SuitesTab } from './SuitesTab';

// jsdom 里 document.hidden 默认 true 会走 10 秒慢档轮询，钉成可见。
beforeAll(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
});

// 全量单测并行跑满时表格首帧会晚于默认的 1 秒等待：这里只验状态机，等待与单条用例超时统一放宽。
const WAIT = { timeout: 8000 };
const TEST_TIMEOUT = 30000;

const CTX = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p1', name: '项目一' },
  versions: [{ id: 'A', name: 'A', status: 'in_progress' }],
  version: { id: 'A', name: 'A' },
  versionScope: 'all',
};

const SUITES = [
  { id: 'su-1', code: 'SU-0001', name: '冒烟批次', environmentId: 'env-1', versionId: 'A', itemCount: 2, scenarioCount: 0 },
  { id: 'su-2', code: 'SU-0002', name: '回归批次', environmentId: 'env-1', versionId: 'A', itemCount: 5, scenarioCount: 1 },
];

type RunResult = { item: { id: string } };
type Invoke = (action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>) => Promise<unknown>;

const invoke = vi.fn<Invoke>();

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => Promise.resolve(method === 'host.context' ? CTX : {})),
  invoke,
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

function Harness({ onRunStarted }: { onRunStarted: (runId: string) => void }) {
  return (
    <HostProvider>
      <EnvsProvider>
        <AntdApp>
          <SuitesTab
            active
            revision={0}
            scopeKey="p1"
            status={null}
            afterWrite={() => undefined}
            openClone={() => undefined}
            onRunStarted={onRunStarted}
          />
        </AntdApp>
      </EnvsProvider>
    </HostProvider>
  );
}

/** 两条套件各有一个行内「运行」按钮（antd 给两字中文自动插空格，loading 时不插）。 */
const runButtons = async (): Promise<[HTMLButtonElement, HTMLButtonElement]> => {
  const buttons = await screen.findAllByRole<HTMLButtonElement>('button', { name: /运\s?行/ }, WAIT);
  expect(buttons).toHaveLength(2);
  return [buttons[0], buttons[1]];
};
const isLoading = (button: HTMLButtonElement): boolean => button.classList.contains('ant-btn-loading');
const lockReason = (button: HTMLButtonElement): string | null =>
  button.querySelector('span[title]')?.getAttribute('title') ?? null;

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
});

describe('the suite row Run action while suites/run is in flight (WHTEST-2555)', () => {
  it('shows the clicked row as loading, locks the other rows and sends suites/run only once', async () => {
    const calls: Record<string, unknown>[] = [];
    let finish: (value: RunResult) => void = () => undefined;
    invoke.mockImplementation(async (action, _method, payload = {}) => {
      if (action === 'suites/list') return { items: SUITES, total: SUITES.length };
      if (action === 'suites/run') {
        calls.push(payload);
        return new Promise<RunResult>((resolve) => {
          finish = resolve;
        });
      }
      return {};
    });
    const onRunStarted = vi.fn();
    render(<Harness onRunStarted={onRunStarted} />);
    const [first, second] = await runButtons();
    expect(isLoading(first)).toBe(false);
    expect(second.disabled).toBe(false);

    // 连点两次，再去点另一行：重渲染之前锁已经生效。
    fireEvent.click(first);
    fireEvent.click(first);
    fireEvent.click(second);

    await waitFor(() => expect(isLoading(first)).toBe(true), WAIT);
    expect(calls).toEqual([{ id: 'su-1', environmentId: 'env-1', projectVersionId: 'A' }]);
    expect(second.disabled).toBe(true);
    expect(lockReason(second)).toBe(zh.suitesRunLaunching);
    expect(first.disabled).toBe(false);

    await waitFor(() => expect(finish).toBeTypeOf('function'), WAIT);
    await act(async () => {
      finish({ item: { id: 'run-1' } });
    });
    await waitFor(() => expect(isLoading(first)).toBe(false), WAIT);
    expect(second.disabled).toBe(false);
    expect(lockReason(second)).toBeNull();
    expect(onRunStarted).toHaveBeenCalledWith('run-1');
  }, TEST_TIMEOUT);

  it('restores the buttons and reports the error when suites/run fails, then takes the next click', async () => {
    let attempts = 0;
    invoke.mockImplementation(async (action) => {
      if (action === 'suites/list') return { items: SUITES, total: SUITES.length };
      if (action === 'suites/run') {
        attempts += 1;
        if (attempts === 1) throw Object.assign(new Error('run_in_progress'), { code: 'run_in_progress' });
        return { item: { id: 'run-2' } };
      }
      return {};
    });
    const onRunStarted = vi.fn();
    render(<Harness onRunStarted={onRunStarted} />);
    const [first, second] = await runButtons();

    fireEvent.click(first);
    await screen.findByText(zh.errorCodes.run_in_progress, {}, WAIT);
    await waitFor(() => expect(isLoading(first)).toBe(false), WAIT);
    expect(second.disabled).toBe(false);
    expect(onRunStarted).not.toHaveBeenCalled();

    // 锁已释放：再点一次照常发起。
    fireEvent.click(first);
    await waitFor(() => expect(onRunStarted).toHaveBeenCalledWith('run-2'), WAIT);
    expect(attempts).toBe(2);
  }, TEST_TIMEOUT);
});
