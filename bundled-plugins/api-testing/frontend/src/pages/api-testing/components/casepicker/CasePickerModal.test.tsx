/**
 * Shared test-case picker pins, migrated from tests/test_api_testing_case_picker_groups.py's
 * `loadPicker` harness that drove the vanilla `ui/casepicker.js`: every review status is
 * requested by default (WHTEST-2408; `approvedOnly` narrows to `statuses: ['approved']`, 版本
 * 范围只认宿主——「当前版本」钉所选版本、「全部版本」不过滤且行内标版本名 版本范围挑选口径),
 * candidates render grouped by requirement document → module, multi-select renders group-all
 * checkboxes with full / partial / disabled states, single-select does not, browsing keeps the
 * document groups collapsed and searching expands them, and excluded (already linked) cases are
 * disabled, tagged and skipped by group selection when the caller passes `exclude`. 一次拉全
 * （WHTEST-2398 口径统一）单独钉：先未关联需求专项通道再翻主通道、按 id 去重、旧提供方忽略参数
 * 不产生重复。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { resetInteropSession } from '../../../../api';
import { HostProvider } from '../../../../hooks/useHost';
import { CasePickerModal } from './CasePickerModal';

const ITEMS = [
  { id: 'c1', code: 'TC-0001', title: '登录成功', module: '登录', priority: 'P1', status: 'approved', requirements: [{ id: 'r1' }], versionId: 'pv-1', versionName: 'V1' },
  { id: 'c2', code: 'TC-0002', title: '订单列表', module: '订单 / 列表', priority: 'P2', status: 'approved', requirements: [{ id: 'r2', documentId: 'doc-order', documentName: '订单需求', moduleId: 'mod-order', moduleName: '订单' }], versionId: 'pv-1', versionName: 'V1' },
  { id: 'c3', code: 'TC-0003', title: '手工用例', module: '安全', priority: 'P1', status: 'approved', requirements: [] },
  { id: 'c4', code: 'TC-0004', title: '无模块', module: '', priority: 'P1', status: 'approved', requirements: [] },
  { id: 'c5', code: 'TC-0005', title: '快照有文档没模块', module: '用例模块', priority: 'P1', status: 'approved', requirements: [{ id: 'r5', documentId: 'doc-x', documentName: '文档X' }] },
  { id: 'c6', code: 'TC-0006', title: '旧快照靠解析', module: '解析模块', priority: 'P1', status: 'approved', requirements: [{ id: 'r6' }] },
  { id: 'c7', code: 'TC-0007', title: '多需求选第一条带文档', module: '多需求', priority: 'P1', status: 'approved', requirements: [{ id: 'r7' }, { id: 'r2' }] },
];

const HOST_CONTEXT = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p-1', name: '演示项目' },
  versions: [{ id: 'pv-1', name: 'V1', status: 'in_progress' }],
  version: { id: 'pv-1', name: 'V1' },
  versionScope: 'all',
};

/** rpc 应答的宿主上下文：用例可按版本范围场景改写（beforeEach 复位）。 */
let hostContext: Record<string, unknown> = { ...HOST_CONTEXT };

const BASE_AVAIL = [
  { pluginId: 'com.wharttest.test-cases', export: 'cases.list@1', available: true },
  { pluginId: 'com.wharttest.test-cases', export: 'cases.get@1', available: true },
  { pluginId: 'com.wharttest.requirements', export: 'requirements.coords@1', available: true },
];
/** listAvailable 应答：按用例改写（目录名用例追加 requirements 的 documents.list@1）。 */
let availItems: { pluginId: string; export: string; available: boolean }[] = [...BASE_AVAIL];
/** cases.list@1 应答的清单条目：按用例改写（beforeEach 复位为全量 ITEMS）。 */
let currentItems: unknown[] = ITEMS;
/**
 * cases.list@1 的自定义应答器（按用例改写）：入参是本次调用的 payload，出参是 { items, total }。
 * 缺省为 null——走下面的全量应答（忽略 page / requirementUnlinked，即「旧提供方」形状）。
 */
let listResponder: ((payload: Record<string, unknown>) => { items: unknown[]; total: number }) | null = null;

let listCalls: Record<string, unknown>[] = [];
let coordCalls: string[][] = [];
let docsCalls = 0;

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => (method === 'host.context' ? Promise.resolve(hostContext) : Promise.resolve({}))),
  invoke: vi.fn(() => Promise.resolve({})),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve(availItems)),
  pluginCall: vi.fn((pluginId: string, exportName: string, payload?: Record<string, unknown>) => {
    if (exportName === 'cases.list@1') {
      const params = payload || {};
      listCalls.push({ ...params });
      if (listResponder) return Promise.resolve(listResponder(params));
      return Promise.resolve({ items: currentItems, total: currentItems.length, page: 1, pageSize: 50 });
    }
    if (exportName === 'requirements.coords@1') {
      coordCalls.push([...((payload as { requirementIds: string[] }).requirementIds)]);
      // 真实提供方形状：{ok, items, missing}（共享 kit 按此解析；这里没有可解析的需求）。
      return Promise.resolve({ items: [], missing: [] });
    }
    if (exportName === 'documents.list@1') {
      docsCalls += 1;
      return Promise.resolve({
        items: [
          { id: 'doc-legacy', name: '遗留需求文档', modules: [{ id: 'mod-legacy', name: '遗留模块' }] },
        ],
      });
    }
    return Promise.reject(new Error(`unexpected export ${exportName}`));
  }),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn(() => () => undefined),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

function renderModal(props: Partial<Parameters<typeof CasePickerModal>[0]> = {}) {
  return render(
    <HostProvider>
      <CasePickerModal open onClose={vi.fn()} onConfirm={vi.fn()} {...props} />
    </HostProvider>,
  );
}

function groupOf(name: string): HTMLElement {
  // Collapsed groups keep their markup but are hidden from the accessibility tree.
  return screen.getByRole('group', { name, hidden: true });
}

/** The group's own collapse toggle: the head is the first child, before the (collapsed) body. */
function toggleOf(name: string): HTMLButtonElement {
  const head = groupOf(name).querySelector('.at-pick-group-head');
  return head?.querySelector('.at-pick-group-toggle') as HTMLButtonElement;
}

function bodyOf(name: string): HTMLElement {
  return groupOf(name).querySelector('.at-pick-group-body') as HTMLElement;
}

function groupCheck(name: string): HTMLInputElement {
  return screen.getByRole('checkbox', { name }) as HTMLInputElement;
}

async function waitForList(): Promise<Record<string, unknown>> {
  await waitFor(() => expect(listCalls.length).toBeGreaterThan(0));
  const first = listCalls[0];
  // RPC 记账早于 React 渲染：行真正出现在 DOM 里才算就绪（否则点击竞态偶发挂）。
  await waitFor(() => {
    const names = screen
      .getAllByRole('checkbox', { hidden: true })
      .map((el) => el.getAttribute('aria-label') || '');
    expect(names.some((name) => name.startsWith('TC-'))).toBe(true);
  });
  // 一次拉全：两条通道（专项 + 主）都收口——确认按钮在 loading 期间禁用，后续交互必须等加载结束。
  await waitFor(() => {
    expect(listCalls.length).toBeGreaterThanOrEqual(2);
    expect(document.querySelector('.at-link-bar .ant-spin')).toBeNull();
  });
  return first;
}

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  hostContext = { ...HOST_CONTEXT };
  availItems = [...BASE_AVAIL];
  currentItems = ITEMS;
  listResponder = null;
  listCalls = [];
  coordCalls = [];
  docsCalls = 0;
});

describe('the shared test-case picker', () => {
  it('requests cases of every review status without a version filter in the all-versions scope and labels rows (版本范围挑选口径)', async () => {
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint' });
    const payload = await waitForList();
    expect(payload.statuses).toBeUndefined();
    // 一次拉全（WHTEST-2398 口径统一）：首个请求是「未关联需求」专项通道，随后主通道同口径。
    expect(payload).toMatchObject({ requirementUnlinked: true, page: 1, pageSize: 200 });
    // 全部版本范围：不钉生效版本，列全部版本的用例。
    expect(payload.projectVersionId).toBeUndefined();
    expect(listCalls[1]).toMatchObject({ page: 1, pageSize: 200 });
    expect(listCalls[1].statuses).toBeUndefined();
    expect(listCalls[1].requirementUnlinked).toBeUndefined();
    expect(listCalls[1].projectVersionId).toBeUndefined();
    // The coordinates of every linked requirement are resolved in one deduplicated batch.
    await waitFor(() => expect(coordCalls).toEqual([['r1', 'r2', 'r5', 'r6', 'r7']]));
    // Snapshot coordinates group the candidates (the provider answered none here).
    expect(groupOf('未关联文档')).toBeTruthy();
    expect(groupOf('订单需求')).toBeTruthy();
    expect(groupOf('文档X')).toBeTruthy();
    expect(groupOf('登录')).toBeTruthy();
    expect(groupOf('未分配模块')).toBeTruthy();
    expect(groupOf('用例模块')).toBeTruthy();
    for (const code of ['TC-0001', 'TC-0002', 'TC-0003', 'TC-0004', 'TC-0005', 'TC-0006', 'TC-0007']) {
      expect(screen.getByRole('checkbox', { name: code, hidden: true })).toBeTruthy();
    }
    // 全部版本范围下每行标注所属版本：行自带展示名优先（版本范围挑选口径）。
    const c1row = screen.getByText('登录成功').closest('.at-pick-row') as HTMLElement;
    expect(c1row.querySelector('.at-pick-version')?.textContent).toBe('V1');
    // 行内没有版本字段的回退宿主版本映射；无版本的行不标。
    const c3row = screen.getByText('手工用例').closest('.at-pick-row') as HTMLElement;
    expect(c3row.querySelector('.at-pick-version')).toBeNull();
    expect(screen.getByText('选择测试用例')).toBeTruthy();
    expect(document.querySelector('.at-dlg-text')?.textContent).toContain('已有场景会在原场景上更新');
    expect(document.querySelector('.at-dlg-text')?.textContent).not.toContain('已通过评审');
    const confirm = screen.getByRole('button', { name: '选择 0 条' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    // Browsing keeps the document groups collapsed (and so do their module groups).
    expect(toggleOf('未关联文档').getAttribute('aria-expanded')).toBe('false');
    expect(bodyOf('未关联文档').hidden).toBe(true);
  });

  it('lists pending / rejected cases and leaves them selectable (WHTEST-2408)', async () => {
    currentItems = [
      { id: 'p1', code: 'TC-0100', title: '待评审用例', module: '', priority: 'P0', status: 'pending', requirements: [] },
      { id: 'r1', code: 'TC-0101', title: '已驳回用例', module: '安全', priority: 'P2', status: 'rejected', requirements: [{ id: 'r1' }] },
    ];
    const onConfirm = vi.fn();
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint', onConfirm });
    const payload = await waitForList();
    expect(payload.statuses).toBeUndefined();
    expect(screen.getByRole('checkbox', { name: 'TC-0100', hidden: true })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'TC-0101', hidden: true })).toBeTruthy();
    expect(screen.queryByText('已关联')).toBeNull();
    fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0100', hidden: true }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0101', hidden: true }));
    fireEvent.click(screen.getByRole('button', { name: '选择 2 条' }));
    expect(onConfirm).toHaveBeenCalledWith([
      { id: 'p1', code: 'TC-0100', title: '待评审用例', module: '', priority: 'P0', status: 'pending' },
      { id: 'r1', code: 'TC-0101', title: '已驳回用例', module: '安全', priority: 'P2', status: 'rejected' },
    ]);
  });

  it('pins the selected version in the current-version scope and drops the row tags', async () => {
    hostContext = { ...HOST_CONTEXT, versionScope: 'current' };
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint' });
    const payload = await waitForList();
    // 「当前版本」范围：请求钉到所选版本，行内不再标版本（语境已被版本切换器锁定）。
    expect(payload.projectVersionId).toBe('pv-1');
    expect(listCalls[1].projectVersionId).toBe('pv-1');
    await waitFor(() => {
      const names = screen
        .getAllByRole('checkbox', { hidden: true })
        .map((el) => el.getAttribute('aria-label') || '');
      expect(names.some((name) => name.startsWith('TC-'))).toBe(true);
    });
    const c1row = screen.getByText('登录成功').closest('.at-pick-row') as HTMLElement;
    expect(c1row.querySelector('.at-pick-version')).toBeNull();
  });

  it('marks a partly picked group as partial and a checked group as fully picked', async () => {
    const onConfirm = vi.fn();
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint', onConfirm });
    await waitForList();
    // Picking one row of the no-document bucket makes its group check partial.
    fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0001', hidden: true }));
    const noDocCheck = groupCheck('选择「未关联文档」下的全部用例');
    expect(noDocCheck.indeterminate).toBe(true);
    expect(noDocCheck.checked).toBe(false);
    // Checking the group picks the rest of it.
    fireEvent.click(noDocCheck);
    expect(noDocCheck.checked).toBe(true);
    expect(noDocCheck.indeterminate).toBe(false);
    const confirm = screen.getByRole('button', { name: '选择 5 条' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledWith([
      { id: 'c1', code: 'TC-0001', title: '登录成功', module: '登录', priority: 'P1', status: 'approved' },
      { id: 'c3', code: 'TC-0003', title: '手工用例', module: '安全', priority: 'P1', status: 'approved' },
      { id: 'c4', code: 'TC-0004', title: '无模块', module: '', priority: 'P1', status: 'approved' },
      { id: 'c6', code: 'TC-0006', title: '旧快照靠解析', module: '解析模块', priority: 'P1', status: 'approved' },
      { id: 'c7', code: 'TC-0007', title: '多需求选第一条带文档', module: '多需求', priority: 'P1', status: 'approved' },
    ]);
  });

  it('a document group check picks every case of that document', async () => {
    const onConfirm = vi.fn();
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint', onConfirm });
    await waitForList();
    // Only c2 carries the 订单需求 snapshot here (the provider answered no coordinates), so the
    // document group holds exactly one case.
    fireEvent.click(groupCheck('选择「订单需求」下的全部用例'));
    fireEvent.click(screen.getByRole('button', { name: '选择 1 条' }));
    expect(onConfirm).toHaveBeenCalledWith([
      { id: 'c2', code: 'TC-0002', title: '订单列表', module: '订单 / 列表', priority: 'P2', status: 'approved' },
    ]);
  });

  it('skips excluded cases in group selection and disables a fully excluded group', async () => {
    const onConfirm = vi.fn();
    renderModal({
      multiple: true,
      exclude: ['c1', 'c3', 'c4', 'c6', 'c7'],
      title: '选择测试用例',
      hintKey: 'aiCasePickHint',
      onConfirm,
    });
    await waitForList();
    // Every case of the no-document bucket is already linked: its check is disabled and unchecked.
    const noDocCheck = groupCheck('选择「未关联文档」下的全部用例');
    expect(noDocCheck.disabled).toBe(true);
    expect(noDocCheck.checked).toBe(false);
    // The linked document group keeps c2 selectable; the excluded c7 would be skipped.
    fireEvent.click(groupCheck('选择「订单需求」下的全部用例'));
    const confirm = screen.getByRole('button', { name: '选择 1 条' }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledWith([
      { id: 'c2', code: 'TC-0002', title: '订单列表', module: '订单 / 列表', priority: 'P2', status: 'approved' },
    ]);
  });

  it('single select shows no group checks, disables already linked cases and expands on search', async () => {
    renderModal({
      multiple: false,
      exclude: ['c2'],
      approvedOnly: true,
      title: '关联测试用例',
      hintKey: 'scenarioCasePickHint',
    });
    const payload = await waitForList();
    expect(payload.statuses).toEqual(['approved']);
    expect(document.querySelector('.at-dlg-text')?.textContent).toContain('已通过评审');
    // Single select (scenario linking): no group-all checkboxes, but the collapsible toggles stay.
    expect(document.querySelectorAll('.at-pick-group-check')).toHaveLength(0);
    expect(document.querySelectorAll('.at-pick-group-toggle').length).toBeGreaterThan(0);
    // The already linked case is disabled with its tag…
    const c2row = screen.getByText('订单列表').closest('.at-pick-row') as HTMLElement;
    // 行里只展示用例名称：编码不再出现在可见文本里（仅保留在 aria-label）。
    expect(screen.queryByText('TC-0002')).toBeNull();
    expect((c2row.querySelector('input') as HTMLInputElement).disabled).toBe(true);
    expect(c2row.className).toContain('is-disabled');
    expect(screen.getByText('已关联')).toBeTruthy();
    // …and single select replaces the previous pick instead of accumulating.
    fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0003', hidden: true }));
    expect((screen.getByRole('button', { name: '选择 1 条' }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0005', hidden: true }));
    expect(screen.getByRole('button', { name: '选择 1 条' })).toBeTruthy();
    // Searching reloads with the keyword and expands the collapsed groups.
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: '订单' } });
    await waitFor(() => {
      const toggles = [...document.querySelectorAll('.at-pick-group-toggle')] as HTMLButtonElement[];
      expect(toggles.length).toBeGreaterThan(0);
      expect(toggles.every((el) => el.getAttribute('aria-expanded') === 'true')).toBe(true);
    }, { timeout: 2000 });
    // 搜索重置两条通道一起重拉（专项在前、主通道在后），清单共 4 次调用。
    await waitFor(() => expect(listCalls.length).toBe(4));
    expect(listCalls[2]).toMatchObject({ keyword: '订单', requirementUnlinked: true, page: 1, pageSize: 200 });
    expect(listCalls[3]).toMatchObject({ keyword: '订单', page: 1, pageSize: 200 });
    expect(listCalls[3].requirementUnlinked).toBeUndefined();
  });

  it('collapses and expands groups in place through the toggle buttons', async () => {
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint' });
    await waitForList();
    const toggle = toggleOf('文档X');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.title).toBe('展开');
    expect(bodyOf('文档X').hidden).toBe(true);
    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.title).toBe('折叠');
    expect(bodyOf('文档X').hidden).toBe(false);
  });

  it('names id-only snapshot groups through the requirements catalog (目录名兜底)', async () => {
    // 提供方带 documents.list@1，清单里有一条老快照（关联需求只有 id、坐标解析不到）：
    // 分组按需求目录的当前文档 / 模块名展示，内部 id 不再出现在组名里。
    availItems = [
      ...BASE_AVAIL,
      { pluginId: 'com.wharttest.requirements', export: 'documents.list@1', available: true },
    ];
    currentItems = [
      {
        id: 'c9',
        code: 'TC-0009',
        title: '旧快照只有id',
        module: '',
        priority: 'P1',
        status: 'approved',
        requirements: [{ id: 'r9', documentId: 'doc-legacy', moduleId: 'mod-legacy' }],
      },
    ];
    const onConfirm = vi.fn();
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint', onConfirm });
    await waitForList();
    // 目录晚到即重渲染升级：文档组与模块组都按当前名称展示。
    await waitFor(() => expect(groupOf('遗留需求文档')).toBeTruthy());
    expect(screen.getByRole('group', { name: '遗留模块', hidden: true })).toBeTruthy();
    expect(screen.queryByRole('group', { name: 'doc-legacy', hidden: true })).toBeNull();
    // 目录一次读取、页会话缓存：重开弹窗不再发第二次 documents.list@1。
    expect(bridge.pluginCall).toHaveBeenCalledWith('com.wharttest.requirements', 'documents.list@1', {});
    expect(docsCalls).toBe(1);
    // 组勾选按同一套名称（键仍是 id）：整组勾选后确认带回该用例。
    fireEvent.click(groupCheck('选择「遗留需求文档」下的全部用例'));
    fireEvent.click(screen.getByRole('button', { name: '选择 1 条' }));
    expect(onConfirm).toHaveBeenCalledWith([
      { id: 'c9', code: 'TC-0009', title: '旧快照只有id', module: '', priority: 'P1', status: 'approved' },
    ]);
  });

  it('一次拉全翻到穷尽：编号靠后的未关联用例不沉底饿死（WHTEST-2398 口径统一）', async () => {
    // 450 条已通过用例（提供方按编号升序、每页 200）：TC-0401..TC-0450 未关联需求，沉在最后。
    const all: Record<string, unknown>[] = [];
    for (let i = 1; i <= 450; i += 1) {
      const unlinked = i > 400;
      all.push({
        id: `c${i}`,
        code: `TC-${String(i).padStart(4, '0')}`,
        title: unlinked ? `未关联用例${i}` : `用例${i}`,
        module: '登录',
        priority: 'P1',
        status: 'approved',
        requirements: unlinked ? [] : [{ id: 'r1' }],
      });
    }
    listResponder = (payload) => {
      const size = Number(payload.pageSize) || 50;
      const pageNo = Number(payload.page) || 1;
      const pool = payload.requirementUnlinked === true
        ? all.filter((c) => (c.requirements as unknown[]).length === 0)
        : all;
      return { items: pool.slice((pageNo - 1) * size, pageNo * size), total: all.length };
    };
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint' });
    await waitForList();
    // 通道次序与翻页穷尽：专项通道 1 页（50 条短页即停、不写 total），主通道 2 页翻到总量。
    expect(listCalls[0]).toMatchObject({ requirementUnlinked: true, page: 1, pageSize: 200 });
    expect(listCalls[1]).toMatchObject({ page: 1, pageSize: 200 });
    expect(listCalls[2]).toMatchObject({ page: 2, pageSize: 200 });
    expect(listCalls[3]).toBeUndefined();
    // 旧清单口径里沉底在窗口之外的未关联用例现在全部可见；清单无重复行。
    expect(screen.getByRole('checkbox', { name: 'TC-0401', hidden: true })).toBeTruthy();
    expect(screen.getByRole('checkbox', { name: 'TC-0450', hidden: true })).toBeTruthy();
    expect(document.querySelectorAll('.at-pick-row')).toHaveLength(450);
    // 「共 N 条」保持提供方的全量口径（专项通道的 50 条不写 total）。
    expect(screen.getByText('共 450 条')).toBeTruthy();
  });

  it('旧提供方忽略 requirementUnlinked 整份返回时按 id 去重，不产生重复行', async () => {
    // 缺省应答就是旧提供方形状：忽略 requirementUnlinked 与 page，整份返回 currentItems。
    renderModal({ multiple: true, title: '选择测试用例', hintKey: 'aiCasePickHint' });
    await waitForList();
    expect(listCalls[0].requirementUnlinked).toBe(true);
    // 两条通道各拉一页（短页即停），专项通道整份返回的行被主通道按 id 去重。
    expect(listCalls.length).toBe(2);
    expect(document.querySelectorAll('.at-pick-row')).toHaveLength(ITEMS.length);
    expect(screen.getByRole('checkbox', { name: 'TC-0001', hidden: true })).toBeTruthy();
  });
});
