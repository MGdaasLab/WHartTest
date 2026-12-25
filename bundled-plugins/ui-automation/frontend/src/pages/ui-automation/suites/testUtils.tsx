import React from 'react';
import { render } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { UiAppProvider, useUiApp } from '../../../app/context';
import { HostProvider } from '../../../hooks/useHost';
import type { BridgeFixture } from '../../../test/mockBridge';
import { installBridge } from '../../../test/mockBridge';
import type { Suite, UiCase } from '../../../types';

/** 业务切片测试的完整 Provider 树（对齐 App.tsx：HostProvider > ConfigProvider > AntdApp > UiAppProvider）。 */
export function renderSlice(ui: React.ReactNode) {
  return render(sliceTree(ui));
}

/** 与 renderSlice 相同的树，供 rerender 场景复用（保持 Provider 状态）。 */
export function sliceTree(ui: React.ReactNode) {
  return (
    <HostProvider>
      <ConfigProvider locale={zhCN}>
        <AntdApp>
          <UiAppProvider>
            {ui}
            <AppProbe />
          </UiAppProvider>
        </AntdApp>
      </ConfigProvider>
    </HostProvider>
  );
}

interface ProbeState {
  tab: string;
  dialog: unknown;
  view: unknown;
}

/**
 * 壳状态探针：行操作（运行 / 脚本）只改 useUiApp 的壳状态、不直接发请求，
 * 本探针把 startRunDialog 与 view 序列化出来供断言接线。
 */
export function AppProbe() {
  const app = useUiApp();
  const state: ProbeState = { tab: app.tab, dialog: app.startRunDialog, view: app.view };
  return <div data-testid="app-probe">{JSON.stringify(state)}</div>;
}

export function probeState(): ProbeState {
  const el = document.querySelector('[data-testid="app-probe"]');
  return JSON.parse((el && el.textContent) || '{}') as ProbeState;
}

export interface SuitesFixtureOpts {
  suitesList?: (payload: Record<string, unknown>) => unknown;
  casesList?: (payload: Record<string, unknown>) => unknown;
  context?: Record<string, unknown> | null;
  handlers?: Record<string, (payload: Record<string, unknown>) => unknown>;
}

export function installSuitesFixture(opts: SuitesFixtureOpts = {}): BridgeFixture {
  return installBridge({
    context: opts.context === undefined
      ? {
          surface: 'page',
          mode: 'light',
          language: 'zh',
          project: { id: 'p-1', name: '演示项目' },
          user: { id: 'u-1', displayName: '测试用户' },
          version: { id: 'pv-1', name: 'v1.0.0', status: 'active' },
          versionId: 'pv-1',
          versionScope: 'current',
          versions: [{ id: 'pv-1', name: 'v1.0.0', status: 'active' }],
        }
      : opts.context,
    handlers: {
      status: () => ({ counts: { cases: 0, suites: 0, runs: 0 }, engine: { ready: true }, onlineNodeCount: 1 }),
      'migration/legacy-environments': () => ({ items: [] }),
      'execution-nodes/list': () => ({ items: [
        { nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' },
      ] }),
      'suites/list': opts.suitesList || (() => ({ items: [], total: 0, page: 1, pageSize: 20 })),
      'cases/list': opts.casesList || (() => ({ items: [], total: 0, page: 1, pageSize: 200 })),
      ...(opts.handlers || {}),
    },
    rpcHandlers: {
      'host.project.environments': () => ({
        items: [{ id: 'env-a', name: '测试环境', baseUrl: 'https://sut.example.test', isDefault: true }],
      }),
      'host.plugin.setup': () => ({ state: 'idle' }),
    },
  });
}

export function makeCase(n: number, overrides: Partial<UiCase> = {}): UiCase {
  const id = `c${n}`;
  return {
    id,
    versionId: 'pv-1',
    code: `UIC-${String(n).padStart(4, '0')}`,
    name: `用例${n}`,
    module: '',
    moduleId: '',
    priority: 'P1',
    origin: 'manual',
    description: '',
    tags: [],
    stepCount: 1,
    whartUiGoal: '',
    whartUiGoalStale: false,
    createdBy: '',
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-02T10:30:00Z',
    ...overrides,
  };
}

export function makeSuite(n: number, overrides: Partial<Suite> = {}): Suite {
  const id = `s${n}`;
  return {
    id,
    versionId: 'pv-1',
    code: `UIS-${String(n).padStart(4, '0')}`,
    name: `套件${n}`,
    description: '',
    caseIds: [],
    caseCount: 0,
    stopOnFail: false,
    createdBy: '',
    createdAt: '2026-01-01T00:00:00Z',
    updatedAt: '2026-01-02T10:30:00Z',
    ...overrides,
  };
}

export function pagedSuites(all: Suite[], payload: Record<string, unknown>) {
  const page = Math.max(1, Number(payload.page || 1));
  const size = Math.max(1, Number(payload.pageSize || 20));
  return {
    items: all.slice((page - 1) * size, page * size),
    total: all.length,
    page,
    pageSize: size,
  };
}