import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BridgeFixture } from '../../../test/mockBridge';
import { removeBridge } from '../../../test/mockBridge';
import type { UiCase } from '../../../types';
import { SuiteEditorModal } from './SuiteEditorModal';
import { installSuitesFixture, makeSuite, renderSlice } from './testUtils';

let fixture: BridgeFixture;

const POOL: UiCase[] = [
  { id: 'c3', code: 'UIC-0003', name: '退出登录' },
  { id: 'c1', code: 'UIC-0001', name: '登录成功并进入工作台' },
  { id: 'c10', code: 'UIC-0010', name: '登录页密码错误提示' },
  { id: 'c2', code: 'UIC-0002', name: '修改手机号' },
] as UiCase[];

const idByCode = new Map(POOL.map((c) => [c.code, c.id]));

/* 树形勾选（t-1285）：叶行 = .ua-cases-import-tree 树节点（编号 + 名称 + 复选框）；
 * 已选顺序列表独立在 .ua-suites-picked（顺序号 + 编号 + 名称 + 上移 / 下移 / 删除）。 */
function treeLeaves(): HTMLElement[] {
  return Array.from(
    document.querySelectorAll('.ua-cases-import-tree .ant-tree-treenode'),
  ).filter((el) => el.querySelector('.ua-cases-import-code')) as HTMLElement[];
}

function leafByCode(code: string): HTMLElement {
  const row = treeLeaves().find((el) => el.querySelector('.ua-cases-import-code')?.textContent === code);
  if (!row) throw new Error('tree leaf not found: ' + code);
  return row;
}

function checkboxOf(row: HTMLElement): HTMLElement {
  // antd 6 树勾选框是 span[role=checkbox][aria-checked]（无 input 元素，jsdom 同构）。
  return row.querySelector('[role="checkbox"]') as HTMLElement;
}

function isChecked(row: HTMLElement): boolean {
  return checkboxOf(row).getAttribute('aria-checked') === 'true';
}

async function check(code: string, on: boolean) {
  // antd 树的勾选框 span 在树挂载的下一拍才出现：等待而非即查（时序脆弱）。
  const box = await waitFor(() => {
    const el = checkboxOf(leafByCode(code));
    expect(el).toBeTruthy();
    return el;
  });
  if ((box.getAttribute('aria-checked') === 'true') !== on) fireEvent.click(box);
}

function pickedRows(): HTMLElement[] {
  return Array.from(document.querySelectorAll('.ua-suites-picked .ua-suites-row')) as HTMLElement[];
}

function pickedByCode(code: string): HTMLElement {
  const row = pickedRows().find((el) => el.querySelector('.ua-suites-code')?.textContent === code);
  if (!row) throw new Error('picked row not found: ' + code);
  return row;
}

function orderNumbers(): string[] {
  return pickedRows().map((row) => (row.querySelector('.ua-suites-no')?.textContent || '').trim());
}

/** 已选行的执行顺序：按行内顺序号排序（顺序号才是执行顺序）。 */
function orderedIds(): string[] {
  const numbered: Array<[number, string]> = [];
  for (const row of pickedRows()) {
    const no = (row.querySelector('.ua-suites-no')?.textContent || '').trim();
    const code = row.querySelector('.ua-suites-code')?.textContent || '';
    if (/^\d+$/.test(no)) numbered.push([Number(no), code]);
  }
  numbered.sort((a, b) => a[0] - b[0]);
  return numbered.map(([, code]) => idByCode.get(code) || code);
}

function actButtons(row: HTMLElement): HTMLElement[] {
  return Array.from(row.querySelectorAll('.ua-suites-acts button')) as HTMLElement[];
}

function openModal(suite: ReturnType<typeof makeSuite> | null = null,
                   onSaved = vi.fn(), onClose = vi.fn()) {
  fixture = installSuitesFixture({ casesList: () => ({ items: POOL.map((c) => ({ ...c })) }) });
  renderSlice(<SuiteEditorModal suite={suite} onSaved={onSaved} onClose={onClose} />);
  return { onSaved, onClose };
}

async function waitPoolReady() {
  // t-1315 默认收起（ImportCaseTree 共用口径）：先等树出组行，再展开全部收起组，叶行可见。
  await waitFor(() => expect(document.querySelectorAll('.ant-tree-treenode').length).toBeGreaterThan(1));
  for (let pass = 0; pass < 4; pass += 1) {
    const closed = [...document.querySelectorAll('.ant-tree-switcher_close')];
    if (!closed.length) break;
    for (const sw of closed) fireEvent.click(sw as HTMLElement);
  }
  await waitFor(() => expect(treeLeaves().length).toBe(4));
}

describe('SuiteEditorModal (新建 / 编辑测试套件 · 树形勾选清单)', () => {
  beforeEach(() => {
    removeBridge();
  });
  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('renders the whole pool as a sorted check tree, unchecked, picked list empty', async () => {
    openModal(null);
    await waitPoolReady();
    expect(screen.getByText(/新建测试套件/)).toBeTruthy();
    // 无需求坐标的用例池落「未关联文档」兜底组，叶按编号排序。
    expect(screen.getByText('未关联文档')).toBeTruthy();
    expect(treeLeaves().map((row) => row.querySelector('.ua-cases-import-code')?.textContent))
      .toEqual(['UIC-0001', 'UIC-0002', 'UIC-0003', 'UIC-0010']);
    for (const row of treeLeaves()) {
      expect(isChecked(row)).toBe(false);
    }
    // 已选顺序列表为空：占位提示（顺序号与行操作都不渲染）。
    expect(screen.getByText(/尚未勾选用例/)).toBeTruthy();
    expect(pickedRows()).toHaveLength(0);
  });

  it('checking appends in check order and refreshes the picked order numbers', async () => {
    openModal(null);
    await waitPoolReady();
    await check('UIC-0003', true);
    await check('UIC-0001', true);
    await check('UIC-0002', true);
    expect(orderedIds()).toEqual(['c3', 'c1', 'c2']);
    expect(orderNumbers()).toEqual(['1', '2', '3']);
    for (const row of pickedRows()) expect(actButtons(row)).toHaveLength(3);
    const upOf = (row: HTMLElement) => within(row).getByRole('button', { name: '上移' }) as HTMLButtonElement;
    const downOf = (row: HTMLElement) => within(row).getByRole('button', { name: '下移' }) as HTMLButtonElement;
    expect(upOf(pickedByCode('UIC-0003')).disabled).toBe(true);
    expect(downOf(pickedByCode('UIC-0002')).disabled).toBe(true);
    expect(downOf(pickedByCode('UIC-0001')).disabled).toBe(false);
  });

  it('unchecking in the tree removes the case and shifts later order numbers forward', async () => {
    openModal(null);
    await waitPoolReady();
    await check('UIC-0003', true);
    await check('UIC-0001', true);
    await check('UIC-0002', true);
    await await check('UIC-0001', false);
    expect(orderedIds()).toEqual(['c3', 'c2']);
    expect(orderNumbers()).toEqual(['1', '2']);
    expect((within(pickedByCode('UIC-0002')).getByRole('button', { name: '下移' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('search filters the tree client-side by code or name and never touches the picked order', async () => {
    openModal(null);
    await waitPoolReady();
    await check('UIC-0003', true);
    const search = screen.getByRole('searchbox', { name: '搜索用例' }) as HTMLInputElement;

    fireEvent.change(search, { target: { value: '0010' } });
    expect(treeLeaves().map((row) => row.querySelector('.ua-cases-import-code')?.textContent)).toEqual(['UIC-0010']);

    fireEvent.change(search, { target: { value: '登录' } });
    expect(treeLeaves().map((row) => row.querySelector('.ua-cases-import-code')?.textContent))
      .toEqual(['UIC-0001', 'UIC-0003', 'UIC-0010']);

    fireEvent.change(search, { target: { value: '不存在的用例' } });
    expect(screen.getByText('没有匹配的用例')).toBeTruthy();
    expect(treeLeaves()).toHaveLength(0);

    fireEvent.change(search, { target: { value: '' } });
    await waitFor(() => expect(treeLeaves()).toHaveLength(4));
    // 搜索不改已选集合与执行顺序。
    expect(orderedIds()).toEqual(['c3']);
  });

  it('editing an existing suite pre-checks its caseIds with order numbers and keeps the order on save', async () => {
    const { onSaved } = openModal(makeSuite(1, { code: 'UIS-0001', name: '冒烟套件', caseIds: ['c2', 'c1'] }));
    await waitPoolReady();
    expect(screen.getByText(/编辑测试套件 · UIS-0001/)).toBeTruthy();
    expect(orderedIds()).toEqual(['c2', 'c1']);
    expect(isChecked(leafByCode('UIC-0002'))).toBe(true);
    expect(isChecked(leafByCode('UIC-0001'))).toBe(true);
    await check('UIC-0003', true);
    expect(orderedIds()).toEqual(['c2', 'c1', 'c3']);
    await check('UIC-0002', false);
    expect(orderedIds()).toEqual(['c1', 'c3']);

    const nameInput = document.getElementById('ua-suite-name') as HTMLInputElement;
    expect(nameInput.value).toBe('冒烟套件');
    fireEvent.change(nameInput, { target: { value: '冒烟套件 v2' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    // 编辑路径：带 id 走 update，取消勾选 c2 后剩余顺序 ['c1','c3'] 原样进请求体
    const update = fixture.invoke.mock.calls.find(([action]) => action === 'suites/update');
    expect(update).toBeTruthy();
    expect(update?.[1]).toBe('POST');
    expect(update?.[2]).toMatchObject({ id: 's1', name: '冒烟套件 v2' });
    expect((update?.[2] as { caseIds: string[] }).caseIds).toEqual(['c1', 'c3']);
  });

  it('move up / down swap adjacent picked rows; remove unchecks the tree leaf too', async () => {
    openModal(makeSuite(1, { code: 'UIS-0001', name: '冒烟套件', caseIds: ['c1', 'c10', 'c2'] }));
    await waitPoolReady();
    expect(orderedIds()).toEqual(['c1', 'c10', 'c2']);
    const upOf = (row: HTMLElement) => within(row).getByRole('button', { name: '上移' }) as HTMLButtonElement;
    const downOf = (row: HTMLElement) => within(row).getByRole('button', { name: '下移' }) as HTMLButtonElement;

    fireEvent.click(downOf(pickedByCode('UIC-0010')));
    expect(orderedIds()).toEqual(['c1', 'c2', 'c10']);
    fireEvent.click(upOf(pickedByCode('UIC-0010')));
    expect(orderedIds()).toEqual(['c1', 'c10', 'c2']);
    expect(upOf(pickedByCode('UIC-0001')).disabled).toBe(true);
    expect(downOf(pickedByCode('UIC-0002')).disabled).toBe(true);

    fireEvent.click(within(pickedByCode('UIC-0010')).getByRole('button', { name: '删除' }));
    expect(orderedIds()).toEqual(['c1', 'c2']);
    // 行内删除同步树勾选态。
    expect(isChecked(leafByCode('UIC-0010'))).toBe(false);
  });

  it('re-renders (check / reorder / search) keep the tree scroll position', async () => {
    openModal(null);
    await waitPoolReady();
    const pool = document.querySelector('.ua-suites-pool') as HTMLElement;
    pool.scrollTop = 40;
    fireEvent.scroll(pool);

    await check('UIC-0003', true);
    expect(pool.scrollTop).toBe(40);
    const search = screen.getByRole('searchbox', { name: '搜索用例' }) as HTMLInputElement;
    fireEvent.change(search, { target: { value: '登录' } });
    expect(pool.scrollTop).toBe(40);
    fireEvent.change(search, { target: { value: '' } });
    await waitFor(() => expect(treeLeaves()).toHaveLength(4));
    expect(pool.scrollTop).toBe(40);
  });

  it('saving a new suite posts the picked order verbatim as caseIds, toasts and closes via onSaved', async () => {
    const { onSaved, onClose } = openModal(null);
    await waitPoolReady();
    await check('UIC-0003', true);
    await check('UIC-0001', true);
    fireEvent.change(document.getElementById('ua-suite-name') as HTMLInputElement, { target: { value: '回归套件' } });
    fireEvent.change(document.getElementById('ua-suite-desc') as HTMLTextAreaElement, { target: { value: '冒烟用例集合' } });
    fireEvent.click(screen.getByRole('checkbox', { name: '任一用例失败后停止后续用例执行' }));
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));

    // 成功 toast 自动消失：先于其余断言抓取
    expect(await screen.findByText('已保存', undefined, { timeout: 3000 })).toBeTruthy();
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
    expect(onClose).not.toHaveBeenCalled();
    const create = fixture.invoke.mock.calls.find(([action]) => action === 'suites/create');
    expect(create).toBeTruthy();
    expect(create?.[1]).toBe('POST');
    expect(create?.[2]).toMatchObject({
      name: '回归套件',
      description: '冒烟用例集合',
      stopOnFail: true,
      caseIds: ['c3', 'c1'],
    });
    expect(screen.getByText('已保存')).toBeTruthy();
  });

  it('required suite name is blocked by local Form validation without a bridge write', async () => {
    let onSavedCalls = 0;
    fixture = installSuitesFixture({ casesList: () => ({ items: POOL.map((c) => ({ ...c })) }) });
    renderSlice(
      <SuiteEditorModal
        suite={null}
        onSaved={() => { onSavedCalls += 1; }}
        onClose={vi.fn()}
      />
    );
    await waitPoolReady();
    await check('UIC-0001', true);
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('请输入套件名称')).toBeTruthy();
    expect(onSavedCalls).toBe(0);
    expect(screen.getByText(/新建测试套件/)).toBeTruthy();
    expect(fixture.invoke.mock.calls.filter(([action]) => action === 'suites/create')).toHaveLength(0);
  });

  it('快照缺文档 / 模块名时按需求目录兜底展示组名（不再显示 doc-xxx 形式的 id）', async () => {
    // 用例快照只在保存时带过坐标才有名称，旧快照常只有 id：打开弹窗拉一次需求目录
    // （requirements.list@1），树分组按目录当前名称兜底；目录缺失时保持 id 回退。
    const pool = [{
      id: 'c9', versionId: 'pv-1', code: 'UIC-0009', name: '下单流程', module: '', moduleId: '', priority: 'P1',
      origin: 'manual', description: '', tags: [], stepCount: 1, whartUiGoal: '', whartUiGoalStale: false,
      createdBy: '', createdAt: '2026-01-01T00:00:00Z', updatedAt: '2026-01-02T10:30:00Z',
      requirements: [{ id: 'r-1', code: 'REQ-1', title: '下单', documentId: 'doc-7', moduleId: 'mod-7' }],
    }] as UiCase[];
    fixture = installSuitesFixture({ casesList: () => ({ items: pool }) });
    fixture.pluginCallHandlers['com.wharttest.requirements|requirements.list@1'] = () => ({
      items: [{ id: 'r-1', code: 'REQ-1', title: '下单', documentId: 'doc-7', documentName: '订单文档', moduleId: 'mod-7', moduleName: '交易模块' }],
      total: 1,
    });
    renderSlice(<SuiteEditorModal suite={null} onSaved={vi.fn()} onClose={vi.fn()} />);
    // 目录晚于首帧到达（组行先以 id 兜底、目录落地后原地升级）：先等文档组行，展开默认收起的
    // 子树（t-1315）后再断言模块组名与叶行。
    await waitFor(() => expect(document.querySelectorAll('.ant-tree-treenode').length).toBeGreaterThan(1));
    await waitFor(() => expect(within(document.body).getByText('订单文档')).toBeTruthy());
    for (let pass = 0; pass < 4; pass += 1) {
      const closed = [...document.querySelectorAll('.ant-tree-switcher_close')];
      if (!closed.length) break;
      for (const sw of closed) fireEvent.click(sw as HTMLElement);
    }
    const poolEl = () => document.querySelector('.ua-suites-pool') as HTMLElement;
    await waitFor(() => expect(within(poolEl()).getByText('交易模块')).toBeTruthy());
    expect(within(poolEl()).getByText('订单文档')).toBeTruthy();
    expect(within(poolEl()).getByText('UIC-0009')).toBeTruthy();
    expect(within(poolEl()).queryByText('doc-7')).toBeNull();
    expect(within(poolEl()).queryByText('mod-7')).toBeNull();
  });
});