/**
 * t-1174：AI 工具写需求数据 → 父级递增 dataChangeSignal → 工作台静默重拉需求列表。
 *
 * 只做工作台级渲染（该工程还没有 App 级 mock host 的先例）：api 打桩，以 listRequirements
 * 的取数次数钉住「首帧恰好一次；信号递增恰好再取一次；同值重渲染不重复取数」。
 * dataChangeSignal 与 newRequirementSignal 是两个独立 prop：前者只重拉列表，后者才开新建抽屉。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { getCopy } from '../../../i18n';
import type { Requirement, RequirementDocument } from '../../../types';
import { RequirementsWorkbench } from './RequirementsWorkbench';

const { mocks, mockHost } = vi.hoisted(() => ({
  mocks: {
    listRequirements: vi.fn(),
    pageRuns: vi.fn(),
  },
  mockHost: {
    onDataChanged: vi.fn(() => () => {}),
  },
}));

vi.mock('../api', () => ({
  api: { listRequirements: mocks.listRequirements, pageRuns: mocks.pageRuns },
  CASES_CREATE_EXPORT: 'testcases.create',
}));

vi.mock('../../../hooks/useHost', () => ({
  useHost: () => mockHost,
}));

beforeEach(() => {
  mocks.listRequirements.mockReset().mockResolvedValue({ items: [], total: 0, stats: {} });
  mocks.pageRuns.mockReset().mockResolvedValue({ runs: [], serverNow: 0 });
  Object.assign(mockHost, {
    ready: true,
    lang: 'zh',
    dark: false,
    t: getCopy('zh'),
    surface: 'page',
    userDisplayName: 'u',
    projectId: 'p1',
    projectName: 'P',
    versionId: 'v1',
    versionName: 'V1',
    versions: [],
    versionNames: {},
    scopePref: 'current',
    canWrite: true,
    readOnlyReasonKey: '',
    navigation: null,
    refresh: () => {},
    onDataChanged: vi.fn(() => () => {}),
  });
});

function el(signal: number, docs: RequirementDocument[] = []) {
  return (
    <AntdApp>
      <RequirementsWorkbench
        docs={docs}
        filterDocId=""
        filterModuleId=""
        onFilterChange={() => {}}
        onDocView={() => {}}
        onDocReview={() => {}}
        onDocSplit={() => {}}
        onDocsChanged={() => {}}
        newRequirementSignal={0}
        dataChangeSignal={signal}
        runningReviewIds={new Set<string>()}
        navigationReqId=""
      />
    </AntdApp>
  );
}

const fetchCount = () => mocks.listRequirements.mock.calls.length;

describe('RequirementsWorkbench dataChangeSignal', () => {
  it('首帧恰好取数一次；信号递增恰好再取一次；同值重渲染不重复取数', async () => {
    const view = render(el(0));
    await expect.poll(fetchCount).toBe(1);

    // 首帧稳定后，同值（0 → 0）重渲染不重复取数（lastSignalRef 的首帧不触发语义）
    view.rerender(el(0));
    expect(fetchCount()).toBe(1);

    // 信号递增（父级收到 host.dataChanged）：恰好再取一次——静默重拉，复用既有 reload
    view.rerender(el(1));
    await expect.poll(fetchCount).toBe(2);
    view.rerender(el(1));
    expect(fetchCount()).toBe(2);

    view.unmount();
  });
});

/**
 * WHTEST-1418 同口径回归：顶栏版本切到某个未上传文档的版本（如 v2）时，
 * 左侧树 / 文档版本筛选 / 空态不得再显示其它版本的文档与模块。
 */
describe('RequirementsWorkbench 版本范围树过滤', () => {
  const docV1 = {
    id: 'doc-a',
    name: '需求规格说明书V1',
    docType: 'PRD',
    modules: [{ id: 'mod-a1', name: '登录模块' }],
    projectVersionId: 'v1',
  } as RequirementDocument;
  const docV2ByField = {
    id: 'doc-b',
    name: '需求规格说明书V2',
    docType: 'PRD',
    modules: [{ id: 'mod-b1', name: '支付模块' }],
    projectVersionId: 'v2',
  } as RequirementDocument;
  // 仅经修订版摘要关联 v2 的变体（主字段为空，versionsSummary[].projectVersionId 命中）
  const docV2BySummary = {
    ...docV2ByField,
    projectVersionId: undefined,
    versionsSummary: [{ id: 'rv-b', versionLabel: 'V2.0', projectVersionId: 'v2' }],
  } as RequirementDocument;

  it('只看 v1：树渲染 v1 文档与模块，projectVersionId 关联 v2 的文档与模块不出现', async () => {
    const view = render(el(0, [docV1, docV2ByField]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    expect(screen.queryByText('需求规格说明书V2')).toBeNull();
    expect(screen.queryByText('支付模块')).toBeNull();
    view.unmount();
  });

  it('只看 v1：仅经 versionsSummary 关联 v2 的文档同样不出现', async () => {
    const view = render(el(0, [docV1, docV2BySummary]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    expect(screen.queryByText('需求规格说明书V2')).toBeNull();
    expect(screen.queryByText('支付模块')).toBeNull();
    view.unmount();
  });

  it('只有 v2 文档时主区域不出现「文档与模块已导入，尚未拆解需求」空态', async () => {
    const view = render(el(0, [docV2ByField]));
    expect(await screen.findByText('当前筛选条件下没有匹配的需求')).toBeTruthy();
    expect(screen.queryByText('文档与模块已导入，尚未拆解需求')).toBeNull();
    view.unmount();
  });

  it('scopePref 改「全部版本」时 v2 文档恢复显示', async () => {
    const view = render(el(0, [docV1, docV2ByField]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    expect(screen.queryByText('需求规格说明书V2')).toBeNull();
    Object.assign(mockHost, { scopePref: 'all' });
    view.rerender(el(0, [docV1, docV2ByField]));
    expect(await screen.findByText('需求规格说明书V2')).toBeTruthy();
    expect(screen.getByText('需求规格说明书V1')).toBeTruthy();
    view.unmount();
  });
});

/**
 * 「文档版本」筛选跟随顶栏版本范围：顶栏选中具体版本时只列关联该版本的文档修订版
 * （不是该文档的全部修订版）；切回「全部版本」恢复列全部修订版。展示格式不变
 * （只显示文档版本自身，t-1333 同口径）。
 */
describe('RequirementsWorkbench 文档版本筛选跟随顶栏版本范围', () => {
  // 两个修订版分别关联 v1 / v2（服务端按 created_at DESC 下发：rv-2 最新在前）。
  const multiVerDoc = {
    id: 'doc-multi',
    name: '多版本规格书',
    docType: 'PRD',
    modules: [{ id: 'mod-multi', name: '登录模块' }],
    versionsSummary: [
      { id: 'rv-2', versionLabel: 'V2', projectVersionId: 'v2', createdAt: '2026-01-02T00:00:00Z' },
      { id: 'rv-1', versionLabel: 'V1', projectVersionId: 'v1', createdAt: '2026-01-01T00:00:00Z' },
    ],
  } as RequirementDocument;

  /** 展开列表「文档版本」筛选下拉并读全部选项文案（antd v6：mousedown 展开，文本在 .ant-select-item-option-content）。 */
  async function docVerOptionLabels(): Promise<string[]> {
    const input = screen.getByLabelText('按文档版本筛选');
    const sel = input.closest('.ant-select') as HTMLElement;
    const trigger = sel.querySelector('.ant-select-selector');
    if (trigger) fireEvent.mouseDown(trigger);
    fireEvent.mouseDown(sel);
    fireEvent.click(sel);
    await screen.findByText('全部文档版本', { selector: '.ant-select-item-option-content' });
    return Array.from(document.querySelectorAll('.ant-select-item-option-content')).map(
      (el) => el.textContent || '',
    );
  }

  it('只看 v1：文档版本筛选只列关联 v1 的修订版', async () => {
    const view = render(el(0, [multiVerDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    expect(await docVerOptionLabels()).toEqual(['全部文档版本', 'V1']);
    view.unmount();
  });

  it('scopePref 改「全部版本」时该文档全部修订版都列出', async () => {
    const view = render(el(0, [multiVerDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    Object.assign(mockHost, { scopePref: 'all' });
    view.rerender(el(0, [multiVerDoc]));
    expect(await docVerOptionLabels()).toEqual(['全部文档版本', 'V2', 'V1']);
    view.unmount();
  });
});

/**
 * WHTEST-2369：顶栏选中具体项目版本且筛选来自同一份文档时，「文档版本」筛选默认选中
 * 该项目版本下最新的修订版（列表默认视图跟随当前版本，不混进旧修订版的拆解结果）；
 * 多份文档时不默认（单值会把其它文档的需求整单藏掉）；用户手动改选后尊重选择。
 */
describe('RequirementsWorkbench 文档版本筛选默认最新修订版（WHTEST-2369）', () => {
  const scopedDoc = {
    id: 'doc-scope',
    name: '版本内规格书',
    docType: 'PRD',
    modules: [{ id: 'mod-scope', name: '登录模块' }],
    versionsSummary: [
      { id: 'rv-new', versionLabel: 'V2', projectVersionId: 'v1', createdAt: '2026-01-02T00:00:00Z' },
      { id: 'rv-old', versionLabel: 'V1', projectVersionId: 'v1', createdAt: '2026-01-01T00:00:00Z' },
    ],
  } as RequirementDocument;
  const otherDoc = {
    id: 'doc-other',
    name: '另一份规格书',
    docType: 'PRD',
    modules: [{ id: 'mod-other', name: '支付模块' }],
    versionsSummary: [
      { id: 'rv-o', versionLabel: 'V1', projectVersionId: 'v1', createdAt: '2026-01-01T00:00:00Z' },
    ],
  } as RequirementDocument;

  const docVersionIdsOf = () =>
    mocks.listRequirements.mock.calls.map((call) => (call[0] as Record<string, unknown>)?.docVersionId);

  /** 等到列表取数带上给定 docVersionId（默认值生效后列表会按它重取）。 */
  async function expectFetchedDocVersion(value: string | undefined) {
    await expect
      .poll(() => docVersionIdsOf().some((v) => v === value))
      .toBe(true);
  }

  it('顶栏选中具体版本且只有一份文档：默认选中该项目版本下最新修订版（rv-new）', async () => {
    const view = render(el(0, [scopedDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    await expectFetchedDocVersion('rv-new');
    expect(docVersionIdsOf().some((v) => v === 'rv-old')).toBe(false);
    view.unmount();
  });

  it('「全部版本」范围不默认：仍停在全部文档版本（docVersionId 不带）', async () => {
    const view = render(el(0, [scopedDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    Object.assign(mockHost, { scopePref: 'all' });
    view.rerender(el(0, [scopedDoc]));
    await expect.poll(() => docVersionIdsOf().some((v) => v === undefined || v === '')).toBe(true);
    view.unmount();
  });

  it('多份文档都在范围内：不默认单个修订版（保持全部文档版本）', async () => {
    const view = render(el(0, [scopedDoc, otherDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    // 稳定后没有任何一次取数带修订版值
    await expect.poll(() => docVersionIdsOf().every((v) => v === undefined || v === '')).toBe(true);
    view.unmount();
  });

  it('用户手动选「全部文档版本」后尊重选择，不自动弹回最新修订版', async () => {
    const view = render(el(0, [scopedDoc]));
    expect(await screen.findByText('登录模块')).toBeTruthy();
    await expectFetchedDocVersion('rv-new');
    const input = screen.getByLabelText('按文档版本筛选');
    const sel = input.closest('.ant-select') as HTMLElement;
    const trigger = sel.querySelector('.ant-select-selector');
    if (trigger) fireEvent.mouseDown(trigger);
    fireEvent.mouseDown(sel);
    fireEvent.click(sel);
    fireEvent.click(screen.getByText('全部文档版本', { selector: '.ant-select-item-option-content' }));
    await expectFetchedDocVersion(undefined);
    // 手动选择后再多拍渲染，仍停在全部文档版本
    view.rerender(el(0, [scopedDoc]));
    const stable = docVersionIdsOf();
    view.rerender(el(0, [scopedDoc]));
    expect(docVersionIdsOf().slice(stable.length).every((v) => v === undefined || v === '')).toBe(true);
    view.unmount();
  });
});
describe('RequirementsWorkbench 服务端排序', () => {
  it('列头切换排序回第 1 页，翻页保留当前排序', async () => {
    const req = { id: 'r1', code: 'REQ-2026-0001', title: '登录', priority: 'P1' } as Requirement;
    mocks.listRequirements.mockResolvedValue({ items: [req], total: 30, stats: {} });
    const header = (label: string) => screen.getAllByText(label)[0].closest('th') as HTMLElement;
    const view = render(el(0, []));
    expect((await screen.findAllByText('需求标题')).length).toBeGreaterThan(0);
    await waitFor(() => expect(mocks.listRequirements).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1, sortBy: 'updated', sortDir: 'desc' }),
    ));
    // 组件挂载后的关键词防抖在 220ms 后会 setPage(1)；先让它落定再翻页，避免把防抖复位当成排序复位。
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 260));
    });

    fireEvent.click(header(getCopy('zh').colTitle));
    await waitFor(() => expect(mocks.listRequirements).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1, sortBy: 'title', sortDir: 'asc' }),
    ));

    const page2Item = screen.getByTitle('2');
    fireEvent.click(page2Item.querySelector('a, button') ?? page2Item);
    await waitFor(() => expect(mocks.listRequirements).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2, sortBy: 'title', sortDir: 'asc' }),
    ));

    fireEvent.click(header(getCopy('zh').colCode));
    await waitFor(() => expect(mocks.listRequirements).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1, sortBy: 'code', sortDir: 'asc' }),
    ));
    view.unmount();
  });
});
