/**
 * AI 拆分弹窗的模块清单跟随所选修订版（需码弹窗切版本模块列表不同步的修复）：
 * - 弹窗里的模块下拉按 visibleModulesOf（t-1120 同口径）按所选文档修订版过滤——v2 才新增的
 *   模块在切到 v1 后不再出现，选项数量同步收缩；
 * - 已选模块在切后的版本不可见时清掉（回落「全部已拆分模块」），不再拿旧版本的选择配新范围。
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { mocks } = vi.hoisted(() => ({
  mocks: {
    documentVersions: vi.fn(),
    pageRuns: vi.fn(),
    savePageRun: vi.fn(),
    deletePageRun: vi.fn(),
  },
}));

vi.mock('../api', () => ({
  api: {
    documentVersions: mocks.documentVersions,
    pageRuns: mocks.pageRuns,
    savePageRun: mocks.savePageRun,
    deletePageRun: mocks.deletePageRun,
  },
}));

vi.mock('../../../api', () => ({
  errMsg: (err: unknown) => String(err),
  formatAiError: vi.fn(),
  openChat: vi.fn(async () => ({})),
}));

vi.mock('../../../hooks/useHost', async () => {
  const { getCopy } = await import('../../../i18n');
  return { useHost: () => ({ lang: 'zh' as const, t: getCopy('zh') }) };
});

import { SplitHandoffDialog } from './SplitHandoffDialog';

/** 修订版清单按 created_at DESC 下发：v2 最新（下标 0），v1 较旧。 */
const DOC = {
  id: 'd1',
  name: 'PRD',
  docType: 'PRD',
  modules: [
    { id: 'm1', name: '登录', requirementCount: 1, firstDocVersionId: 'v1' },
    { id: 'm3', name: '新增', requirementCount: 2, firstDocVersionId: 'v2' },
  ],
  versionsSummary: [{ id: 'v2' }, { id: 'v1' }],
};

function selects(): HTMLElement[] {
  return Array.from(document.querySelectorAll<HTMLElement>('.ant-select'));
}

function openDropdown(index: number): void {
  const sel = selects()[index];
  // antd v6 下拉的展开序列（与 rc-select 的 jsdom 行为对齐）：selector 的 mousedown 起开关，
  // 根元素再补 mousedown + click 保证箭头区点击也能展开。
  const trigger = sel.querySelector('.ant-select-selector');
  if (trigger) fireEvent.mouseDown(trigger);
  fireEvent.mouseDown(sel);
  fireEvent.click(sel);
}

async function pickOption(index: number, label: string): Promise<void> {
  openDropdown(index);
  const opt = await screen.findByText(label, { selector: '.ant-select-item-option-content' });
  fireEvent.click(opt);
}

async function expectOption(index: number, label: string, present: boolean): Promise<void> {
  openDropdown(index);
  if (present) {
    // antd v6 的选项文本在 .ant-select-item-option-content 里（option 根没有直接文本节点）。
    expect(await screen.findByText(label, { selector: '.ant-select-item-option-content' })).toBeTruthy();
  } else {
    await waitFor(() => expect(screen.queryByText(label, { selector: '.ant-select-item-option-content' })).toBeNull());
  }
}

beforeEach(() => {
  mocks.documentVersions.mockReset().mockResolvedValue({ versions: [{ id: 'v2', versionLabel: 'V2', projectVersionName: 'v1.0' }, { id: 'v1', versionLabel: 'V1' }] });
  mocks.pageRuns.mockReset().mockResolvedValue({ runs: [], serverNow: 0 });
  mocks.savePageRun.mockReset().mockResolvedValue({});
  mocks.deletePageRun.mockReset().mockResolvedValue({});
});

describe('SplitHandoffDialog 模块清单跟随修订版', () => {
  it('最新修订版 v2 显示全部模块；切到 v1 后 v2 新增模块从清单消失', async () => {
    render(
      <AntdApp>
        <SplitHandoffDialog open documents={[DOC]} onClose={() => {}} />
      </AntdApp>,
    );
    await waitFor(() => expect(mocks.documentVersions).toHaveBeenCalledWith('d1'));
    await expectOption(2, '新增', true);
    // 勾上新模块后切回旧修订版
    await pickOption(2, '新增');
    await pickOption(1, 'V1');
    await waitFor(() => expect(within(selects()[2]).getByText('全部已拆分模块')).toBeTruthy());
    await expectOption(2, '登录', true);
    await expectOption(2, '新增', false);
  });

  it('修订版下拉只显示文档版本自身，不拼项目版本后缀', async () => {
    render(
      <AntdApp>
        <SplitHandoffDialog open documents={[DOC]} onClose={() => {}} />
      </AntdApp>,
    );
    await waitFor(() => expect(mocks.documentVersions).toHaveBeenCalledWith('d1'));
    // v2 带 projectVersionName（t-1333 同口径）：选项只显示 V2，不再出现「V2 · v1.0」。
    await expectOption(1, 'V2', true);
    await expectOption(1, 'V2 · v1.0', false);
  });

  it('列表筛选了修订版时（presetDocVersionId）打开弹窗默认选中它（t-1343）', async () => {
    render(
      <AntdApp>
        <SplitHandoffDialog open documents={[DOC]} presetDocVersionId="v1" onClose={() => {}} />
      </AntdApp>,
    );
    await waitFor(() => expect(mocks.documentVersions).toHaveBeenCalledWith('d1'));
    // 版本下拉（下标 1）的已选项是筛选中的 V1，而不是最新的 V2
    await waitFor(() => expect(within(selects()[1]).getByText('V1')).toBeTruthy());
  });


  it('预选模块时以模块自己的修订版优先（WHTEST-1634）：列表筛选的旧修订版不再抢占', async () => {
    // m3 是 v2 才新增的模块：列表「文档版本」筛选还停在 v1 时，弹窗预选修订版必须取
    // 模块所在的 v2——拿旧修订版拆它只会有空章节（不生成需求点）。
    render(
      <AntdApp>
        <SplitHandoffDialog
          open
          documents={[DOC]}
          presetModuleId="m3"
          presetDocVersionId="v1"
          onClose={() => {}}
        />
      </AntdApp>,
    );
    await waitFor(() => expect(mocks.documentVersions).toHaveBeenCalledWith('d1'));
    await waitFor(() => expect(within(selects()[1]).getByText('V2')).toBeTruthy());
    // 模块下拉保持预选的新增模块（v2 口径下它可见）
    await waitFor(() => expect(within(selects()[2]).getByText('新增')).toBeTruthy());
  });

  it('未带 presetDocVersionId 时仍默认最新修订版（matchedVersionId → rows[0] 回退不回退）', async () => {
    render(
      <AntdApp>
        <SplitHandoffDialog open documents={[DOC]} onClose={() => {}} />
      </AntdApp>,
    );
    await waitFor(() => expect(mocks.documentVersions).toHaveBeenCalledWith('d1'));
    // DOC 无 matchedVersionId：回退到 rows[0]（created_at DESC 的最新 V2）
    await waitFor(() => expect(within(selects()[1]).getByText('V2')).toBeTruthy());
  });
});