import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import App from './App';
import { HostProvider } from './hooks/useHost';
import { BridgeMock, installBridge, makeStatusHandler, sampleSetup, sampleStatus } from './test/bridgeMock';

let bridge: BridgeMock;

beforeEach(() => {
  bridge = installBridge(
    new BridgeMock({
      rpcHandler: makeStatusHandler(sampleStatus(), sampleSetup()),
    }),
  );
});

afterEach(() => cleanup());

describe('App shell', () => {
  it('renders the voice-input page after the host handshake', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    expect(await screen.findByText('说出来，记下来')).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId('components-summary')).toBeTruthy());
    expect(((screen.getByTestId('master-switch')) as HTMLElement).getAttribute('aria-checked')).toBe('true');
    expect(bridge.startHandshake).toHaveBeenCalled();
  });

  it('applies host-pushed theme tokens and dark mode', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    await screen.findByText('说出来，记下来');
    bridge.pushTheme(true, { '--bg': '#1f2026', '--accent': '#00aaf7' });
    await waitFor(() => expect(document.documentElement.dataset.theme).toBe('dark'));
    expect(document.documentElement.style.getPropertyValue('--bg')).toBe('#1f2026');
  });

  it('switches copy when the host pushes an en context', async () => {
    render(
      <HostProvider>
        <App />
      </HostProvider>,
    );
    await screen.findByText('说出来，记下来');
    bridge.pushContext({ language: 'en' });
    expect(await screen.findByText('Speak it, jot it down')).toBeTruthy();
  });
});