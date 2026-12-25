import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { HostProvider } from '../hooks/useHost';
import { installBridge, removeBridge } from '../test/mockBridge';
import { UiAppProvider, useUiApp } from './context';
import type { UiAppContextValue } from './contracts';
import { UiAppShell } from './UiAppShell';

function Probe({ action }: { action: (app: UiAppContextValue) => void }) {
  const app = useUiApp();
  return (
    <button type="button" onClick={() => action(app)}>
      打开浮层
    </button>
  );
}

const baseHandlers = {
  status: () => ({ counts: { cases: 1, suites: 0, runs: 0 }, engine: { ready: true } }),
  'migration/legacy-environments': () => ({ items: [] }),
  'exports/script-preview': () => ({ filename: 'ui_cases.py', code: 'def test_demo():\n    pass\n' }),
};

async function renderOverlay(action: (app: UiAppContextValue) => void) {
  const utils = render(
    <HostProvider>
      <AntdApp>
        <UiAppProvider>
          <Probe action={action} />
          <UiAppShell />
        </UiAppProvider>
      </AntdApp>
    </HostProvider>,
  );
  fireEvent.click(await screen.findByRole('button', { name: '打开浮层' }));
  return utils;
}

describe('UiAppShell overlays', () => {
  beforeEach(() => {
    removeBridge();
    installBridge({ handlers: { ...baseHandlers } });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('keeps the page mounted while the modal-form CaseEditor is open', async () => {
    renderOverlay((app) => app.openCaseEditor(null));
    expect(await screen.findByTestId('case-editor')).not.toBeNull();
    expect(screen.getByTestId('case-editor-title').textContent).toContain('新建 UI 用例');
    expect(document.querySelector('main.ua-app')).not.toBeNull();
  });

  it('keeps the page mounted while the Drawer-form ScriptPreview is open', async () => {
    renderOverlay((app) => app.openScriptPreview({ caseIds: ['c-1'] }));
    expect(await screen.findByRole('textbox', { name: /脚本预览/ })).not.toBeNull();
    expect(document.querySelector('main.ua-app')).not.toBeNull();
  });
});
