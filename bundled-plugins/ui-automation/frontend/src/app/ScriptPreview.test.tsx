import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { HostProvider } from '../hooks/useHost';
import { installBridge, removeBridge, type BridgeFixture } from '../test/mockBridge';
import { UiAppProvider, useUiApp } from './context';
import { UiAppShell } from './UiAppShell';

/** Test-only probe: opens the script preview the way business slices would (contracts.openScriptPreview). */
function Probe() {
  const app = useUiApp();
  return (
    <button type="button" onClick={() => app.openScriptPreview({ caseIds: ['c1'] })}>
      打开脚本预览
    </button>
  );
}

function renderHarness() {
  return render(
    <HostProvider>
      <AntdApp>
        <UiAppProvider>
          <Probe />
          <UiAppShell />
        </UiAppProvider>
      </AntdApp>
    </HostProvider>,
  );
}

const baseHandlers = {
  status: () => ({ counts: { cases: 1, suites: 0, runs: 0 }, engine: { ready: true } }),
  'migration/legacy-environments': () => ({ items: [] }),
  'exports/script-preview': () => ({ filename: 'ui_cases.py', code: 'def test_demo():\n    pass\n' }),
  'exports/script-zip': () => ({ filename: 'ui_cases.zip', mimeType: 'application/zip', contentBase64: 'UEsDBA==' }),
};

let fixture: BridgeFixture;

describe('ScriptPreview', () => {
  beforeEach(() => {
    removeBridge();
    fixture = installBridge({ handlers: { ...baseHandlers } });
    Object.defineProperty(window.navigator, 'clipboard', {
      value: { writeText: vi.fn(async () => undefined) },
      configurable: true,
    });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
    vi.restoreAllMocks();
  });

  it('loads the preview into an editable textarea, copies edited content and has no per-script download', async () => {
    renderHarness();
    fireEvent.click(await screen.findByRole('button', { name: '打开脚本预览' }));
    const box = (await screen.findByRole('textbox', { name: /脚本预览/ })) as HTMLTextAreaElement;
    await waitFor(() => expect(box.value).toContain('def test_demo'));
    fireEvent.change(box, { target: { value: 'def test_edited():\n    pass\n' } });

    fireEvent.click(screen.getByRole('button', { name: /复制代码/ }));
    await waitFor(() => expect(window.navigator.clipboard.writeText).toHaveBeenCalledWith('def test_edited():\n    pass\n'));

    // WHTEST-2672: 单脚本下载按钮已下线，只保留复制代码与 pytest 压缩包导出。
    expect(screen.queryByRole('button', { name: /下载当前脚本/ })).toBeNull();
  });

  it('exports the pytest zip through the host download channel', async () => {
    renderHarness();
    fireEvent.click(await screen.findByRole('button', { name: '打开脚本预览' }));
    await screen.findByRole('textbox', { name: /脚本预览/ });
    fireEvent.click(screen.getByRole('button', { name: /下载 pytest 压缩包/ }));
    await waitFor(() => expect(fixture.download).toHaveBeenCalledTimes(1));
    expect(fixture.download).toHaveBeenCalledWith(
      expect.objectContaining({ filename: 'ui_cases.zip', mimeType: 'application/zip', contentBase64: 'UEsDBA==' }),
    );
  });

  it('does not write the preview back after leaving while the request is in flight', async () => {
    let resolve!: (value: { filename: string; code: string }) => void;
    const gate = new Promise<{ filename: string; code: string }>((res) => { resolve = res; });
    fixture.handlers['exports/script-preview'] = () => gate;
    renderHarness();
    fireEvent.click(await screen.findByRole('button', { name: '打开脚本预览' }));
    expect(await screen.findByText('加载中…')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /关闭|Close/ }));
    resolve({ filename: 'late.py', code: 'late' });
    await waitFor(() => expect(screen.queryByRole('textbox', { name: /脚本预览/ })).toBeNull());
    expect(screen.queryByText(/late\.py/)).toBeNull();
  });
});