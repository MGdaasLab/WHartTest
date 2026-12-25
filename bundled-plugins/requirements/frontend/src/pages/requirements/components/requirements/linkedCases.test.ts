/**
 * t-1295：关联用例第二组（UI 自动化用例）的降级口径。
 *
 * 用例组独立探测与取数：提供方未装 / 停用 / 项目未授权、或取数失败时只静默隐藏 UI 组
 * （uiByReq 保持空），功能用例组的取数与整列可用性（status）完全不受影响。
 */
import { renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getCopy } from '../../../../i18n';
import { useLinkedCases } from './linkedCases';

const { listAvailableMock, pluginCallMock } = vi.hoisted(() => ({
  listAvailableMock: vi.fn(),
  pluginCallMock: vi.fn(),
}));

vi.mock('../../../../api', () => ({
  errCode: (e: unknown) => String((e as { code?: string })?.code || ''),
  formatAiError: (e: unknown) => String((e as { code?: string })?.code || ''),
  listAvailable: listAvailableMock,
  navigateToPlugin: vi.fn(),
  pluginCall: pluginCallMock,
}));

const copy = getCopy('zh');
const TEST_CASES = 'com.wharttest.test-cases';
const UI = 'com.wharttest.ui-automation';

beforeEach(() => {
  listAvailableMock.mockReset();
  pluginCallMock.mockReset();
  listAvailableMock.mockImplementation(async (pluginId: string) =>
    pluginId === UI ? [{ export: 'cases.list@1', available: true }] : [{ export: 'cases.list_by_requirements@1', available: true }]);
  pluginCallMock.mockImplementation(async (pluginId: string, exportName: string) => {
    if (pluginId === UI && exportName === 'cases.list@1') {
      return { items: [{ id: 'ui-1', code: 'UI-001', name: '冒泡', module: '登录', priority: 'P1', stepCount: 2, versionId: 'v1', updatedAt: '', latestExec: { status: 'passed' }, requirements: [{ id: 'req-1' }] }] };
    }
    return { byRequirement: { 'req-1': { total: 1, cases: [{ id: 'c-1', code: 'TC-1', title: '登录', status: 'approved', stepsCount: 3 }] } } };
  });
});

describe('useLinkedCases 双组取数与降级', () => {
  it('两个提供方都可用：功能用例与 UI 用例各自到位，UI 组按需求快照拆组', async () => {
    const { result } = renderHook(() => useLinkedCases('p1|v1', 'v1', copy));
    result.current.ensure(['req-1']);
    await waitFor(() => expect(result.current.status).toBe('ready'));
    await waitFor(() => expect(result.current.uiByReq.get('req-1')?.total).toBe(1));
    expect(result.current.byReq.get('req-1')?.total).toBe(1);
    expect(result.current.uiByReq.get('req-1')?.cases[0]).toMatchObject({ code: 'UI-001', execStatus: 'passed' });
  });

  it('ui-automation 未装 / 停用 / 项目未授权：UI 组静默缺席，功能用例组照常（不报错）', async () => {
    listAvailableMock.mockImplementation(async (pluginId: string) =>
      pluginId === UI ? [] : [{ export: 'cases.list_by_requirements@1', available: true }]);
    const { result } = renderHook(() => useLinkedCases('p1|v1', 'v1', copy));
    result.current.ensure(['req-1']);
    await waitFor(() => expect(result.current.status).toBe('ready'));
    expect(result.current.byReq.get('req-1')?.total).toBe(1);
    expect(result.current.uiByReq.size).toBe(0);
  });

  it('UI 组取数失败：只丢 UI 组（uiByReq 清空），功能用例组与整列可用性不受影响', async () => {
    pluginCallMock.mockImplementation(async (pluginId: string) => {
      if (pluginId === UI) throw { code: 'plugin_interop_rate_limited' };
      return { byRequirement: { 'req-1': { total: 2, cases: [] } } };
    });
    const { result } = renderHook(() => useLinkedCases('p1|v1', 'v1', copy));
    result.current.ensure(['req-1']);
    await waitFor(() => expect(result.current.status).toBe('ready'));
    expect(result.current.byReq.get('req-1')?.total).toBe(2);
    expect(result.current.uiByReq.size).toBe(0);
  });
});
