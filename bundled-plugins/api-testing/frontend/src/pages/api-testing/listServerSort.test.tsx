/**
 * Server-side list sorting wiring: a header sort resets to page 1 and sends sortBy/sortDir;
 * changing pages afterwards keeps the active sort.
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../api';
import { HostProvider } from '../../hooks/useHost';
import { EnvsProvider } from '../../hooks/useEnvs';
import { SuitesTab } from './SuitesTab';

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

const listCalls: Record<string, unknown>[] = [];
const allSuites = Array.from({ length: 60 }, (_, index) => ({
  id: `s${index + 1}`,
  code: `SU-${String(index + 1).padStart(4, '0')}`,
  name: `套件 ${index + 1}`,
  updatedAt: '2026-01-01T00:00:00.000000Z',
}));

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => {
    if (method === 'host.context') return Promise.resolve(BASE_CTX);
    if (method === 'host.project.environments') return Promise.resolve({ items: [] });
    return Promise.resolve({});
  }),
  invoke: vi.fn(async (action: string, _method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    if (action === 'suites/list') {
      listCalls.push({ ...payload });
      const page = Number(payload.page) || 1;
      const pageSize = Number(payload.pageSize) || 20;
      return {
        items: allSuites.slice((page - 1) * pageSize, page * pageSize),
        total: allSuites.length,
      };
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
  onDataChanged: vi.fn(() => () => undefined),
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

const waitForCall = async (predicate: (payload: Record<string, unknown>) => boolean) => {
  await waitFor(() => expect(listCalls.some(predicate)).toBe(true));
  return [...listCalls].reverse().find(predicate) as Record<string, unknown>;
};

describe('server-sorted list tables', () => {
  beforeEach(() => {
    cleanup();
    vi.clearAllMocks();
    resetInteropSession();
    listCalls.length = 0;
  });

  it('sorts on the server, resets to page 1 on a sort change, and keeps the sort across pages', async () => {
    render(<Harness />);
    await waitForCall((payload) => payload.page === 1);
    await screen.findByText('套件 1');

    // Go to page 2 without sorting.
    const pageTwo = document.querySelector('.ant-pagination-item-2') as HTMLElement;
    expect(pageTwo).toBeTruthy();
    const pageTwoLink = pageTwo.querySelector('a') as HTMLElement;
    fireEvent.click(pageTwoLink);
    await waitForCall((payload) => payload.page === 2);
    expect(listCalls.some((payload) => payload.sortBy !== undefined)).toBe(false);

    // Click the name column header: sort ascends and jumps back to page 1.
    fireEvent.click(screen.getByText('名称'));
    const asc = await waitForCall(
      (payload) => payload.sortBy === 'name' && payload.sortDir === 'asc' && payload.page === 1,
    );
    expect(asc.pageSize).toBe(20);

    // Clicking again flips the direction and stays on page 1.
    fireEvent.click(screen.getByText('名称'));
    await waitForCall(
      (payload) => payload.sortBy === 'name' && payload.sortDir === 'desc' && payload.page === 1,
    );

    // Paging afterwards carries the active sort.
    const pageTwoAgain = document.querySelector('.ant-pagination-item-2') as HTMLElement;
    fireEvent.click(pageTwoAgain.querySelector('a') as HTMLElement);
    const pageTwoSorted = await waitForCall(
      (payload) => payload.page === 2 && payload.sortBy === 'name' && payload.sortDir === 'desc',
    );
    expect(pageTwoSorted.pageSize).toBe(20);
  });
});
