import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import type { BridgeFixture } from '../../../test/mockBridge';
import { removeBridge } from '../../../test/mockBridge';
import type { Suite } from '../../../types';
import { SuitesTab } from './SuitesTab';
import { installSuitesFixture, makeSuite, pagedSuites, probeState, sliceTree } from './testUtils';

let fixture: BridgeFixture;

function listCalls(): Record<string, unknown>[] {
  return fixture.invoke.mock.calls
    .filter(([action]) => action === 'suites/list')
    .map(([, , payload]) => payload as Record<string, unknown>);
}

function lastListCall(): Record<string, unknown> {
  const list = listCalls();
  return list[list.length - 1] as Record<string, unknown>;
}

async function locateSuiteAction(row: HTMLElement, name: string) {
  const inline = within(row).queryByRole('button', { name });
  if (inline) return inline;
  fireEvent.click(within(row).getByRole('button', { name: '更多操作' }));
  return screen.findByRole('menuitem', { name });
}

async function chooseSuiteAction(row: HTMLElement, name: string) {
  fireEvent.click(await locateSuiteAction(row, name));
}

function actionDisabled(el: HTMLElement): boolean {
  return (el as HTMLButtonElement).disabled === true || el.getAttribute('aria-disabled') === 'true';
}

/** 单条套件的列表夹具：行操作「编辑」经 suites/get 打开这条套件的编辑弹窗。 */
function installEditableSuite(handlers: Record<string, (payload: Record<string, unknown>) => unknown> = {}) {
  const suite = makeSuite(1, { name: '冒烟套件', caseIds: ['c1'], caseCount: 1 });
  fixture = installSuitesFixture({
    suitesList: () => pagedSuites([suite], { page: 1, pageSize: 20 }),
    handlers: { 'suites/get': () => ({ item: suite }), ...handlers },
  });
}

/** 渲染列表 → 行操作「编辑」打开编辑弹窗 → 改名称，停在点「保存」之前。 */
async function openEditorAndRename(nextName: string) {
  render(sliceTree(<SuitesTab keyword="" />));
  await waitFor(() => expect(screen.getByText('UIS-0001')).toBeTruthy());
  const row = screen.getByText('UIS-0001').closest('tr') as HTMLElement;
  await chooseSuiteAction(row, '编辑');
  await screen.findByText(/编辑测试套件 · UIS-0001/);
  fireEvent.change(document.getElementById('ua-suite-name') as HTMLInputElement, { target: { value: nextName } });
}

describe('SuitesTab (测试套件列表)', () => {
  beforeEach(() => {
    removeBridge();
  });
  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('renders the paged list: pageSize 20, pager stays visible and paging keeps the params', async () => {
    const all = Array.from({ length: 25 }, (_, i) => makeSuite(i + 1));
    fixture = installSuitesFixture({ suitesList: (payload) => pagedSuites(all, payload) });
    render(sliceTree(<SuitesTab keyword="" />));

    await waitFor(() => expect(screen.getAllByText(/UIS-\d{4}/).length).toBe(20), { timeout: 4000 });
        expect(screen.getByText(/共 25 条/)).toBeTruthy();

    const pageItem = document.querySelector('.ant-pagination-item-2 a');
    expect(pageItem).not.toBeNull();
    fireEvent.click(pageItem as HTMLElement);
    await waitFor(() => expect(screen.getByText('UIS-0021')).toBeTruthy(), { timeout: 4000 });
    const last = lastListCall();
    expect(last.page).toBe(2);
    expect(last.pageSize).toBe(20);
  });

  it('shows the non-filtered empty state with New Suite, and the filtered one with Clear Filters', async () => {
    fixture = installSuitesFixture();
    const view = render(sliceTree(<SuitesTab keyword="" />));

    await waitFor(() => expect(screen.getAllByRole('button', { name: '新建套件' }).length).toBe(2));
    expect(screen.getByText('当前版本还没有测试套件')).toBeTruthy();
    expect(screen.getByText('将多条 UI 用例按业务顺序串联，支持共享提取变量与失败即停策略。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '清空筛选' })).toBeNull();

    view.rerender(sliceTree(<SuitesTab keyword="login" />));
    await waitFor(() => expect(screen.getByRole('button', { name: '清空筛选' })).toBeTruthy());
    expect(screen.getByText('没有符合筛选条件的记录')).toBeTruthy();

    const callsBefore = listCalls().length;
    fireEvent.click(screen.getByRole('button', { name: '清空筛选' }));
    await waitFor(() => expect(listCalls().length).toBeGreaterThan(callsBefore));
    // 套件页签没有本地过滤条件：清空筛选按旧 data-s-reset 口径回第一页重取（搜索词由壳持有）
    expect(lastListCall().page).toBe(1);
  });

  it('reloads from page 1 with the trimmed keyword when the shell keyword changes', async () => {
    fixture = installSuitesFixture();
    const view = render(sliceTree(<SuitesTab keyword="" />));
    await waitFor(() => expect(listCalls().length).toBeGreaterThan(0));

    view.rerender(sliceTree(<SuitesTab keyword="  回归  " />));
    await waitFor(() => {
      const last = lastListCall();
      expect(last.keyword).toBe('回归');
      expect(last.page).toBe(1);
    });
  });

  it('falls back from the last page when its only suite is deleted, and reports suites/delete', async () => {
    const all = Array.from({ length: 21 }, (_, i) => makeSuite(i + 1));
    fixture = installSuitesFixture({
      suitesList: (payload) => pagedSuites(all, payload),
      handlers: {
        'suites/delete': (payload) => {
          const idx = all.findIndex((s) => s.id === payload.id);
          if (idx >= 0) all.splice(idx, 1);
          return {};
        },
      },
    });
    render(sliceTree(<SuitesTab keyword="" />));

    await waitFor(() => expect(screen.getAllByText(/UIS-\d{4}/).length).toBe(20));
    fireEvent.click(document.querySelector('.ant-pagination-item-2 a') as HTMLElement);
    await waitFor(() => expect(screen.getByText('UIS-0021')).toBeTruthy(), { timeout: 4000 });

    // 行菜单删除 → 确认框「确定删除测试套件…」→ 点「删除」
    const row = (await screen.findByText('UIS-0021')).closest('tr') as HTMLElement;
    await chooseSuiteAction(row, '删除');
    const dialog = await screen.findByText(/确定删除测试套件「套件21」/);
    expect(dialog).toBeTruthy();
    const confirm = dialog.closest('.ant-modal') as HTMLElement;
    fireEvent.click(within(confirm).getByRole('button', { name: /删\s*除/ }));

    // 删除成功先弹「已删除」toast（自动消失，先于翻页回退断言抓取）
    expect(await screen.findByText('已删除', undefined, { timeout: 2000 })).toBeTruthy();
    await waitFor(() => {
      const del = fixture.invoke.mock.calls.find(([action]) => action === 'suites/delete');
      expect(del?.[2]).toMatchObject({ id: 's21' });
      // 删除末页最后一条后回退页码并重取
      expect(listCalls().some((p) => Number(p.page) === 1)).toBe(true);
      expect(screen.getByText('UIS-0020')).toBeTruthy();
    }, { timeout: 4000 });
  });

  it('wires row actions: run opens the start dialog with suiteIds, script previews the suite script', async () => {
    fixture = installSuitesFixture({ suitesList: () => pagedSuites([makeSuite(1, { name: '冒烟套件' })], { page: 1, pageSize: 20 }) });
    render(sliceTree(<SuitesTab keyword="" />));
    await waitFor(() => expect(screen.getByText('UIS-0001')).toBeTruthy());

    const row = (await screen.findByText('UIS-0001')).closest('tr') as HTMLElement;
    await chooseSuiteAction(row, '运行');
    expect(probeState().dialog).toEqual({ caseIds: [], suiteIds: ['s1'] });

    await chooseSuiteAction(row, '脚本');
    expect(probeState().view).toEqual({ kind: 'script-preview', opts: { suiteId: 's1' } });
  });

  it('编辑只从行操作按钮打开：名称点击不再触发编辑弹框', async () => {
    fixture = installSuitesFixture({
      suitesList: () => pagedSuites([makeSuite(1, { name: '冒烟套件' })], { page: 1, pageSize: 20 }),
      handlers: {
        'suites/get': () => ({ item: makeSuite(1, { name: '冒烟套件', caseIds: ['c1'], caseCount: 1 }) }),
      },
    });
    render(sliceTree(<SuitesTab keyword="" />));
    await waitFor(() => expect(screen.getByText('UIS-0001')).toBeTruthy());

    // 点击名称不打开编辑弹框。
    fireEvent.click(screen.getByText('冒烟套件'));
    expect(screen.queryByText(/编辑测试套件 · UIS-0001/)).toBeNull();

    // 行操作按钮仍然打开编辑弹框。
    const row = screen.getByText('UIS-0001').closest('tr') as HTMLElement;
    await chooseSuiteAction(row, '编辑');
    await waitFor(() => expect(screen.getByText(/编辑测试套件 · UIS-0001/)).toBeTruthy());
    const getCall = fixture.invoke.mock.calls.find(([action]) => action === 'suites/get');
    expect(getCall?.[2]).toMatchObject({ id: 's1' });
  });

  it('编辑保存成功后关闭编辑弹窗并重取列表（WHTEST-2534）', async () => {
    installEditableSuite();
    await openEditorAndRename('冒烟套件 v2');
    const listsBefore = listCalls().length;

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    // 成功 toast 自动消失：先于其余断言抓取
    expect(await screen.findByText('已保存', undefined, { timeout: 2000 })).toBeTruthy();
    const update = fixture.invoke.mock.calls.find(([action]) => action === 'suites/update');
    expect(update?.[2]).toMatchObject({ id: 's1', name: '冒烟套件 v2' });
    // 保存成功：编辑弹窗关闭，列表随之重取。
    await waitFor(() => expect(screen.queryByText(/编辑测试套件 · UIS-0001/)).toBeNull());
    await waitFor(() => expect(listCalls().length).toBeGreaterThan(listsBefore));
  });

  it('新建保存成功后同样关闭弹窗，重取后的列表里出现新套件', async () => {
    const all: Suite[] = [];
    fixture = installSuitesFixture({
      suitesList: (payload) => pagedSuites(all, payload),
      handlers: {
        'suites/create': (payload) => {
          all.push(makeSuite(1, { name: String(payload.name) }));
          return { item: all[0] };
        },
      },
    });
    render(sliceTree(<SuitesTab keyword="" />));
    await waitFor(() => expect(screen.getAllByRole('button', { name: '新建套件' }).length).toBe(2));

    fireEvent.click(screen.getAllByRole('button', { name: '新建套件' })[0] as HTMLElement);
    await screen.findByText('新建测试套件');
    fireEvent.change(document.getElementById('ua-suite-name') as HTMLInputElement, { target: { value: '回归套件' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    expect(await screen.findByText('已保存', undefined, { timeout: 2000 })).toBeTruthy();
    await waitFor(() => expect(screen.queryByText('新建测试套件')).toBeNull());
    // 一次保存只提交一次 suites/create。
    expect(fixture.invoke.mock.calls.filter(([action]) => action === 'suites/create')).toHaveLength(1);
    await waitFor(() => expect(screen.getByText('回归套件')).toBeTruthy());
  });

  it('保存失败时编辑弹窗保持打开，已填内容不丢', async () => {
    installEditableSuite({
      'suites/update': () => { throw new Error('保存失败'); },
    });
    await openEditorAndRename('冒烟套件 v2');

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    expect(await screen.findByText('保存失败', undefined, { timeout: 2000 })).toBeTruthy();
    expect(screen.getByText(/编辑测试套件 · UIS-0001/)).toBeTruthy();
    expect((document.getElementById('ua-suite-name') as HTMLInputElement).value).toBe('冒烟套件 v2');
  });

  it('disables write actions when the host marks the project read-only, keeps script/edit enabled', async () => {
    fixture = installSuitesFixture({
      suitesList: () => pagedSuites([makeSuite(1)], { page: 1, pageSize: 20 }),
      context: {
        surface: 'page',
        mode: 'light',
        language: 'zh',
        project: { id: 'p-1', name: '演示项目' },
        version: { id: 'pv-1', name: 'v1.0.0' },
        versionId: 'pv-1',
        versionScope: 'current',
        versions: [{ id: 'pv-1', name: 'v1.0.0' }],
        canWrite: false,
        readOnlyReasonKey: 'plugin_readonly_in_project',
      },
    });
    render(sliceTree(<SuitesTab keyword="" />));

    await waitFor(() => expect(screen.getByText('UIS-0001')).toBeTruthy());
    expect((screen.getByRole('button', { name: '新建套件' }) as HTMLButtonElement).disabled).toBe(true);
    const actionRow = (await screen.findByText('UIS-0001')).closest('tr') as HTMLElement;
    expect(actionDisabled(await locateSuiteAction(actionRow, '运行'))).toBe(true);
    expect(actionDisabled(await locateSuiteAction(actionRow, '删除'))).toBe(true);
    expect(actionDisabled(await locateSuiteAction(actionRow, '脚本'))).not.toBe(true);
    expect(actionDisabled(await locateSuiteAction(actionRow, '编辑'))).not.toBe(true);
    // 名称列（点击可编辑）在只读态保持可点（旧 suites.js 只锁运行 / 删除）
    expect(screen.getByText('套件1')).toBeTruthy();
  });

  it('sorts on the server, resets to page 1 on a sort change, and keeps the sort across pages', async () => {
    const all = Array.from({ length: 25 }, (_, i) => makeSuite(i + 1));
    fixture = installSuitesFixture({ suitesList: (payload) => pagedSuites(all, payload) });
    render(sliceTree(<SuitesTab keyword="" />));

    await waitFor(() => expect(screen.getAllByText(/UIS-\d{4}/).length).toBe(20), { timeout: 4000 });
    expect(lastListCall().sortBy).toBeUndefined();

    // 先翻到第 2 页（不带排序参数），再点表头：排序变化回第一页。
    fireEvent.click(document.querySelector('.ant-pagination-item-2 a') as HTMLElement);
    await waitFor(() => expect(lastListCall().page).toBe(2), { timeout: 4000 });
    expect(lastListCall().sortBy).toBeUndefined();

    const clickHeader = (label: string) => {
      const head = document.querySelector('.ant-table-thead') as HTMLElement;
      fireEvent.click(within(head).getByText(label));
    };
    clickHeader('名称');
    await waitFor(
      () => expect(lastListCall()).toMatchObject({ sortBy: 'name', sortDir: 'asc', page: 1 }),
      { timeout: 4000 },
    );
    clickHeader('名称');
    await waitFor(
      () => expect(lastListCall()).toMatchObject({ sortBy: 'name', sortDir: 'desc', page: 1 }),
      { timeout: 4000 },
    );

    // 翻页保留当前排序。
    fireEvent.click(document.querySelector('.ant-pagination-item-2 a') as HTMLElement);
    await waitFor(
      () => expect(lastListCall()).toMatchObject({ page: 2, sortBy: 'name', sortDir: 'desc' }),
      { timeout: 4000 },
    );
  });
});
