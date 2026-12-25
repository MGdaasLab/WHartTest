import React from 'react';
import { App as AntdApp } from 'antd';
import { UiAppProvider } from '../../../app/context';
import { HostProvider } from '../../../hooks/useHost';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';
import type { UiCase, UiStep } from '../../../types';

/** 测试用例夹具：与旧行为测试 uiAutomationCaseEditor.test.ts 的 CASE 同一条用例。 */
const step = (over: Partial<UiStep>): UiStep => ({
  id: '',
  no: 0,
  name: '',
  action: 'click',
  locator: { strategy: 'css', value: '' },
  value: '',
  expected: '',
  assertType: '',
  attrName: '',
  extractSource: '',
  extractVar: '',
  timeoutMs: 0,
  screenshot: false,
  continueOnFail: false,
  disabled: false,
  note: '',
  ...over,
});

export const CASE: UiCase = {
  id: 'c1',
  versionId: 'pv-1',
  code: 'UIC-0001',
  name: '登录成功并进入工作台',
  module: '登录',
  moduleId: 'm1',
  priority: 'P0',
  origin: 'manual',
  description: '主链路',
  tags: ['smoke'],
  stepCount: 2,
  whartUiGoal: '',
  whartUiGoalStale: false,
  createdBy: 'u-1',
  createdAt: '2026-01-01T00:00:00Z',
  updatedAt: '2026-01-01T00:00:00Z',
  preconditions: '已有账号',
  steps: [
    step({ id: 's1', no: 1, name: '打开登录页', action: 'goto', locator: { strategy: 'css', value: '' }, value: '/login', screenshot: true }),
    step({ id: 's2', no: 2, name: '点击登录', action: 'click', locator: { strategy: 'role', value: 'button:登录' } }),
  ],
};

export const baseHandlers = {
  status: () => ({ counts: { cases: 1, suites: 0, runs: 0 }, engine: { ready: true }, onlineNodeCount: 1 }),
  'migration/legacy-environments': () => ({ items: [] }),
  'execution-nodes/list': () => ({ items: [] }),
};

export const baseRpc = {
  'host.project.environments': () => ({ items: [] }),
  'host.plugin.setup': () => ({ state: 'idle' }),
};

/** 与 App.tsx 相同的壳：HostProvider > antd App > UiAppProvider。 */
export function wrapWithShell(ui: React.ReactElement): React.ReactElement {
  return (
    <HostProvider>
      <AntdApp>
        <UiAppProvider>{ui}</UiAppProvider>
      </AntdApp>
    </HostProvider>
  );
}

export function installTestBridge(opts: { handlers?: Record<string, unknown>; rpcHandlers?: Record<string, unknown> } = {}): BridgeFixture {
  removeBridge();
  return installBridge({
    handlers: { ...baseHandlers, ...(opts.handlers || {}) } as never,
    rpcHandlers: { ...baseRpc, ...(opts.rpcHandlers || {}) } as never,
  });
}


