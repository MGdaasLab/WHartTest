import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { AiGenerate } from './AiGenerate';
import { createPickerSession, updateScope } from '../../../api';
import { buildRequirementTree } from '../utils/tree';
import { getCopy } from '../../../i18n';
import type { RequirementCandidate } from '../../../types';

const t = getCopy('zh');

const mocks = vi.hoisted(() => ({
  prepare: vi.fn(),
  pickerLoadTree: vi.fn(),
  requirementsAvailable: vi.fn(async () => true),
  attachRequirementSources: vi.fn(async (items: unknown[]) => items),
  notifyCaseChanges: vi.fn(async () => undefined),
  acknowledgeRequirementChanges: vi.fn(async () => undefined),
  acknowledgeRequirementTags: vi.fn(async () => undefined),
  openChatSession: vi.fn(),
  closeSpy: vi.fn(),
}));

vi.mock('../../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api')>();
  return {
    ...actual,
    prepare: mocks.prepare,
    pickerLoadTree: mocks.pickerLoadTree,
    requirementsAvailable: mocks.requirementsAvailable,
    attachRequirementSources: mocks.attachRequirementSources,
    notifyCaseChanges: mocks.notifyCaseChanges,
    acknowledgeRequirementChanges: mocks.acknowledgeRequirementChanges,
    acknowledgeRequirementTags: mocks.acknowledgeRequirementTags,
    openChatSession: mocks.openChatSession,
    resolveError: vi.fn((e: unknown) => String(e)),
  };
});

// AppDialog reads the host context for its bilingual chrome; the test renders without the host.
vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' }),
}));

const candidate: RequirementCandidate = {
  id: 'r1',
  code: 'REQ-001',
  title: '登录成功',
  priority: 'P1',
  moduleName: '认证模块',
  description: '描述',
  documentId: 'd1',
  documentName: '用户文档',
  docVersionId: 'dv1',
  moduleId: 'm1',
};

/** Fill a real session object the way pickerLoadTree would (tree + candidates + counts). */
function fillSession(session: ReturnType<typeof createPickerSession>): void {
  session.items = new Map([['r1', candidate]]);
  session.total = 1;
  session.fetched = 1;
  session.tree = buildRequirementTree(
    [{
      id: 'r1', code: 'REQ-001', title: '登录成功', count: 2, change: '',
      documentId: 'd1', documentName: '用户文档', moduleId: 'm1', moduleName: '认证模块',
    }],
    'zh',
    t.noDocument,
    t.noModule,
    [],
  );
}

function renderDialog(
  syncRequest?: { candidates: RequirementCandidate[] } | null,
  onDone?: () => void,
  onHandoffFailed?: () => void,
) {
  return render(
    <ConfigProvider>
      <AntdApp>
        <AiGenerate
          open
          lang="zh"
          t={t}
          versionId="v1"
          syncRequest={syncRequest ?? null}
          onClose={mocks.closeSpy}
          onDone={onDone ?? (() => {})}
          onHandoffFailed={onHandoffFailed}
        />
      </AntdApp>
    </ConfigProvider>,
  );
}

// 需求树默认收起（WHTEST-2383）：按文档 / 模块行找切换箭头，展开后需求行才可见。
const switcherOf = (label: string): HTMLElement => {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  const sw = node.querySelector('.ant-tree-switcher') as HTMLElement;
  expect(sw, `${label} 行应有展开箭头`).toBeTruthy();
  return sw;
};

const expandReqTree = (): void => {
  fireEvent.click(switcherOf('用户文档'));
  fireEvent.click(switcherOf('认证模块'));
};

describe('AiGenerate requirement picking', () => {
  beforeEach(() => {
    mocks.prepare.mockReset();
    mocks.pickerLoadTree.mockReset();
    mocks.attachRequirementSources.mockClear();
    mocks.acknowledgeRequirementTags.mockClear();
    mocks.closeSpy.mockClear();
    // 宿主对话面板默认不可用：弹窗留在进度监视步（面板可用时见下方 handoff 用例）。
    mocks.openChatSession.mockReset();
    mocks.openChatSession.mockResolvedValue(false);
    updateScope({ versionId: 'v1' });
    // No stored job: the restore path falls back to the selection step.
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') throw new Error('job_not_found');
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.pickerLoadTree.mockImplementation(
      async (session: ReturnType<typeof createPickerSession>, _kw: string) => fillSession(session),
    );
  });

  /** 建任务 → 勾选 → 开始生成；返回记录到的 ai/job-create 载荷。 */
  async function startGeneration(): Promise<Array<Record<string, unknown>>> {
    const creates: Array<Record<string, unknown>> = [];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-get') throw new Error('job_not_found');
      if (action === 'ai/job-create') {
        creates.push({ ...(payload || {}) });
        return {
          ok: true,
          job: {
            id: 'job-1',
            status: 'running',
            batches: [],
            items: [],
            requirements: [],
            warnings: [],
            progress: { batchCount: 1, doneBatches: 0, failedBatches: 0, itemCount: 0 },
          },
        };
      }
      if (action === 'ai/job-discard') return { ok: true };
      throw new Error(`unexpected prepare: ${action}`);
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(screen.getByText(/已选 1 条需求/)).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: t.startGenerate }));
    await waitFor(() => expect(creates.length).toBe(1));
    return creates;
  }

  it('closes the dialog right away on launch and lets the chat drawer take over (统一其他插件口径)', async () => {
    // 与需求拆解 / UI 自动化一致：开始生成即离开本弹窗（不展示「生成中」阶段），过程交给
    // 宿主的 AI 对话面板——面板在首个系统会话出现时由后台轮询弹出。
    const creates: Array<Record<string, unknown>> = [];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-get') throw new Error('job_not_found');
      if (action === 'ai/job-create') {
        creates.push({ ...(payload || {}) });
        return {
          ok: true,
          job: { id: 'job-1', status: 'running', batches: [], items: [], requirements: [], warnings: [], progress: {} },
        };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    const Host = () => {
      const [open, setOpen] = React.useState(true);
      return (
        <AiGenerate
          open={open}
          lang="zh"
          t={t}
          versionId="v1"
          syncRequest={null}
          onClose={() => setOpen(false)}
          onDone={() => {}}
        />
      );
    };
    render(
      <ConfigProvider>
        <AntdApp>
          <Host />
        </AntdApp>
      </ConfigProvider>,
    );
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(screen.getByText(/已选 1 条需求/)).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: t.startGenerate }));
    await waitFor(() => expect(creates.length).toBe(1));
    // 系统执行：页面直接创建服务端任务（driver=server），需求快照由页面带齐。
    expect(creates[0].driver).toBe('server');
    expect(creates[0].projectVersionId).toBe('v1');
    expect((creates[0].requirements as Array<{ id: string }>).map((r) => r.id)).toEqual(['r1']);
    expect(mocks.attachRequirementSources).toHaveBeenCalledTimes(1);
    // 建任务即关弹窗（不等首个会话）；会话还没出现，面板尚未弹出。
    await waitFor(() => expect(screen.queryByText(t.aiGenerating)).toBeNull());
    expect(mocks.openChatSession).not.toHaveBeenCalled();
  });

  it('hands the running job to the chat drawer on its first system session and closes', async () => {
    const running = {
      ok: true,
      job: {
        id: 'job-1',
        status: 'running',
        batches: [],
        items: [],
        requirements: [],
        warnings: [],
        // 批次序决定聚焦哪条会话；残缺条目被丢弃。
        chatSessions: [
          { batchIndex: 1, sessionId: 'sess-second' },
          { batchIndex: 0, sessionId: ' sess-first ' },
          { batchIndex: 2 },
        ],
        progress: { batchCount: 2, doneBatches: 0, failedBatches: 0, itemCount: 0 },
      },
    };
    const creates: Array<Record<string, unknown>> = [];
    // 打开弹窗时没有在途任务（回到选择步）；建任务之后每次轮询都看到带系统会话的运行中任务。
    let created = false;
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-get') {
        if (!created) throw new Error('job_not_found');
        return running;
      }
      if (action === 'ai/job-create') {
        creates.push({ ...(payload || {}) });
        created = true;
        return running;
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.openChatSession.mockResolvedValue(true);
    renderDialog();
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(screen.getByText(/已选 1 条需求/)).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: t.startGenerate }));
    await waitFor(() => expect(creates.length).toBe(1));

    // 建任务即关弹窗（发起即离场）；首个系统会话出现：宿主对话面板弹出并聚焦第一条（批次序）会话。
    await waitFor(() => expect(mocks.openChatSession).toHaveBeenCalledTimes(1));
    expect(mocks.openChatSession).toHaveBeenCalledWith('sess-first');
    await waitFor(() => expect(mocks.closeSpy).toHaveBeenCalledTimes(1));
  });

  it('polls fast until the first system session shows up, then settles back to the normal cadence', async () => {
    vi.useFakeTimers();
    let gets = 0;
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        gets += 1;
        // 建任务后的头两次轮询会话还没建（批次刚开跑），第三次带上系统会话。
        return {
          ok: true,
          job: {
            id: 'job-1',
            status: 'running',
            batches: [],
            items: [],
            requirements: [],
            warnings: [],
            ...(gets >= 3 ? { chatSessions: [{ batchIndex: 0, sessionId: 'sess-1' }] } : {}),
            progress: { batchCount: 1, doneBatches: 0, failedBatches: 0, itemCount: 0 },
          },
        };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.openChatSession.mockResolvedValue(true);
    try {
      renderDialog({ candidates: [candidate] });
      // 建任务即轮询一次（0ms），之后每 300ms 一次：600ms 处拿到系统会话并交给面板。
      await vi.advanceTimersByTimeAsync(0);
      expect(gets).toBeGreaterThanOrEqual(1);
      await vi.advanceTimersByTimeAsync(600);
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.openChatSession).toHaveBeenCalledWith('sess-1');
      expect(mocks.closeSpy).toHaveBeenCalledTimes(1);
      const getsAtHandoff = gets;
      // 交接后弹窗已关，任务照常在后台盯：回到 2 秒一次的常规节奏（不再是 300ms）。
      await vi.advanceTimersByTimeAsync(1500);
      expect(gets).toBe(getsAtHandoff);
      await vi.advanceTimersByTimeAsync(600);
      expect(gets).toBeGreaterThan(getsAtHandoff);
      expect(mocks.openChatSession).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('falls back to the normal cadence when the job yields no session soon (queued / cooling down)', async () => {
    vi.useFakeTimers();
    let gets = 0;
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        gets += 1;
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    try {
      renderDialog({ candidates: [candidate] });
      // 加密等待 10 秒后不再 300ms 一次；任务还在跑、会话还没出，面板不打开也不报错。
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(10600);
      const getsAtCutoff = gets;
      await vi.advanceTimersByTimeAsync(1200);
      expect(gets).toBe(getsAtCutoff);
      await vi.advanceTimersByTimeAsync(900);
      expect(gets).toBe(getsAtCutoff + 1);
      expect(mocks.openChatSession).not.toHaveBeenCalled();
      expect(mocks.closeSpy).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('refreshes the page list when a poll sees more written items (fallback for a missed live push)', async () => {
    // 写工具落库的即时刷新走宿主实时通道；通道没接上（断线重连的空档）时，轮询看到已写入
    // 条数变多就刷新——条数没变的轮询不重复刷新。
    vi.useFakeTimers();
    const onDone = vi.fn();
    let gets = 0;
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        gets += 1;
        // 轮询序号 → 已写入条数：1 → 0，2 → 1，3 → 1，4 → 2。
        const itemCount = [0, 1, 1, 2][Math.min(gets, 4) - 1];
        return {
          ok: true,
          job: {
            id: 'job-1',
            status: 'running',
            batches: [],
            items: [],
            requirements: [],
            warnings: [],
            chatSessions: [{ batchIndex: 0, sessionId: 'sess-1' }],
            progress: { batchCount: 1, doneBatches: 0, failedBatches: 0, itemCount },
          },
        };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.openChatSession.mockResolvedValue(true);
    try {
      renderDialog({ candidates: [candidate] }, onDone);
      // 建任务 + 首轮（条数 0）→ 交给对话面板，回到 2 秒一次的常规轮询。
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      expect(onDone).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(2100); // 第 2 轮：条数 1 → 刷新
      expect(onDone).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(2000); // 第 3 轮：条数还是 1 → 不刷新
      expect(onDone).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(2000); // 第 4 轮：条数 2 → 刷新
      expect(onDone).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the start button disabled while nothing is picked', async () => {
    renderDialog();
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    const start = screen.getByRole('button', { name: t.startGenerate }) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    expect(screen.getByText('2 条', { selector: '.tc-req-count' })).toBeTruthy();
  });

  it('drops a pick whose requirement reports deleted after a reload', async () => {
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') throw new Error('job_not_found');
      throw new Error(`unexpected prepare: ${action}`);
    });
    // First load offers r1 live; the reload marks it deleted and drops it from the tree.
    mocks.pickerLoadTree
      .mockImplementationOnce(async (session: ReturnType<typeof createPickerSession>) =>
        fillSession(session))
      .mockImplementationOnce(async (session: ReturnType<typeof createPickerSession>) => {
        fillSession(session);
        session.items.set('r1', { ...candidate, changeTag: 'deleted' });
        session.tree = buildRequirementTree([], 'zh', t.noDocument, t.noModule, []);
      });
    renderDialog();

    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(screen.getByText(/已选 1 条需求/)).toBeTruthy());

    const input = screen.getByPlaceholderText(t.searchRequirements) as HTMLInputElement;
    fireEvent.change(input, { target: { value: '任意' } });
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 13, which: 13 });

    // The deleted requirement no longer renders, and its stale pick is gone from the count.
    await waitFor(() => expect(screen.queryByText('登录成功')).toBeNull());
    expect(screen.getByText(/已选 0 条需求/)).toBeTruthy();
  });

  it('reloads the picker tree when the search keyword is submitted', async () => {
    renderDialog();
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy());
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());

    const input = screen.getByPlaceholderText(t.searchRequirements) as HTMLInputElement;
    fireEvent.change(input, { target: { value: '密码' } });
    // AppSearch fires onSearch through antd Input's onPressEnter (key or keyCode 13).
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 13, which: 13 });
    await waitFor(() => expect(mocks.pickerLoadTree).toHaveBeenCalledTimes(2));
    expect(mocks.pickerLoadTree.mock.calls[1][1]).toBe('密码');
  });

  it('renders the tree and keeps picks working when the data lands after a real async delay', async () => {
    // 回归钉子（选择器不重渲染）：候选数据像真实桥一样在宏任务后才到达，到达后树必须
    // 出现且可勾选——不许停在空 loading 态。
    mocks.pickerLoadTree.mockImplementation(
      async (session: ReturnType<typeof createPickerSession>) => {
        await new Promise((resolve) => setTimeout(resolve, 30));
        fillSession(session);
      },
    );
    renderDialog();

    // The select step header is up while the load is in flight; the tree renders once the
    // delayed data has landed (the original defect left the picker blank after data arrival).
    await waitFor(() => expect(screen.getByText(/已选 0 条需求/)).toBeTruthy());
    await waitFor(() => expect(screen.getByText('用户文档')).toBeTruthy(), { timeout: 3000 });
    expandReqTree();
    await waitFor(() => expect(screen.getByText('登录成功')).toBeTruthy());
    fireEvent.click(screen.getByText('登录成功'));
    await waitFor(() => expect(screen.getByText(/已选 1 条需求/)).toBeTruthy());
  });

  it('runs one sync job per requirement version and lands each group in its own version (版本范围挑选口径)', async () => {
    // 全部版本模式的一键同步可跨版本勾选：按需求自身项目版本分组顺序建任务——任务管线
    // 单版本，分组保证「旧版本的需求生成旧版本的用例」；行内无版本时回退生效版本。
    vi.useFakeTimers();
    const creates: Array<Record<string, unknown>> = [];
    const discards: Array<Record<string, unknown>> = [];
    const jobViews = [
      // 组1（v1）的摘要（终态）与全量视图，随后是组2（v-old）的。itemCount 与 items 长度
      // 一致（不齐会被「生成数 > 明细数」判成 truncated，走失败收尾）。
      { ok: true, job: { id: 'job-1', status: 'done', applied: true, appliedCount: 2, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r1'] }], items: [], warnings: [], progress: { itemCount: 1 } } },
      { ok: true, job: { id: 'job-1', status: 'done', applied: true, appliedCount: 2, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r1'] }], items: [{ id: 'c1', code: 'TC-0001', title: '登录成功' }], warnings: [], progress: { itemCount: 1 } } },
      { ok: true, job: { id: 'job-2', status: 'done', applied: true, appliedCount: 3, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r2'] }], items: [], warnings: [], progress: { itemCount: 1 } } },
      { ok: true, job: { id: 'job-2', status: 'done', applied: true, appliedCount: 3, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r2'] }], items: [{ id: 'c2', code: 'TC-0002', title: '旧版登录' }], warnings: [], progress: { itemCount: 1 } } },
    ];
    const createResults = [
      { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], requirements: [], warnings: [], progress: {} } },
      { ok: true, job: { id: 'job-2', status: 'running', batches: [], items: [], requirements: [], warnings: [], progress: {} } },
    ];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-create') {
        creates.push({ ...(payload || {}) });
        return createResults.shift();
      }
      if (action === 'ai/job-get') return jobViews.shift();
      if (action === 'ai/job-discard') {
        discards.push({ ...(payload || {}) });
        return { ok: true };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    const oldRow: RequirementCandidate = {
      ...candidate, id: 'r2', code: 'REQ-002', title: '旧版登录', projectVersionId: 'v-old',
    };
    try {
      renderDialog({ candidates: [candidate, oldRow] });

      // 两组按序建任务：组1 r1 无行内版本 → 回退生效版本 v1；组2 r2 行内版本 v-old。
      // 组1 建任务后立即轮询一次，首轮即终态 → 当场续跑组2（成功组当场丢弃）；
      // 组2 不等对话面板，按 2 秒常规节奏轮询。
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      expect(creates.map((c) => c.projectVersionId)).toEqual(['v1', 'v-old']);
      expect(
        creates.map((c) => (c.requirements as Array<{ id: string }>).map((r) => r.id)),
      ).toEqual([['r1'], ['r2']]);

      // 组2 落定 → 队列跑完，无失败 → 聚合计数提示后关闭。
      await vi.advanceTimersByTimeAsync(2100);
      await vi.advanceTimersByTimeAsync(0);
      expect(jobViews).toEqual([]);
      // 关闭两次：发起即离场（建任务）+ 全部队列跑完的收尾（把一键同步候选清掉）。
      expect(mocks.closeSpy).toHaveBeenCalledTimes(2);
      // 丢弃也钉住各组自己的版本：组1 v1、组2 v-old。
      expect(discards).toEqual([
        { jobId: 'job-1', driver: 'server', projectVersionId: 'v1' },
        { jobId: 'job-2', driver: 'server', projectVersionId: 'v-old' },
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps draining the version-group queue after the dialog auto-closed for the chat panel', async () => {
    // 弹窗是「交给对话面板」自动关掉的，不是用户关的：在途任务落定后仍要续跑剩下的版本组
    // （用户手动关弹窗才会放下后续组，行为不变）。后续任务不再抢对话面板的焦点。
    vi.useFakeTimers();
    const running = (id: string, withSession: boolean) => ({
      ok: true,
      job: {
        id,
        status: 'running',
        batches: [],
        items: [],
        requirements: [],
        warnings: [],
        ...(withSession ? { chatSessions: [{ batchIndex: 0, sessionId: `sess-${id}` }] } : {}),
        progress: {},
      },
    });
    const settled = (id: string, code: string, title: string, count: number) => [
      {
        ok: true,
        job: { id, status: 'done', applied: true, appliedCount: count, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: [`r-${id}`] }], items: [], warnings: [], progress: { itemCount: 1 } },
      },
      {
        ok: true,
        job: { id, status: 'done', applied: true, appliedCount: count, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: [`r-${id}`] }], items: [{ id: `c-${id}`, code, title }], warnings: [], progress: { itemCount: 1 } },
      },
    ];
    // job-1：首轮轮询带系统会话（交接）；落定。job-2：全程不带会话（不抢焦点）。
    const jobViews = [
      running('job-1', true),
      ...settled('job-1', 'TC-0001', '登录成功', 2),
      running('job-2', false),
      ...settled('job-2', 'TC-0002', '旧版登录', 3),
    ];
    const creates: Array<Record<string, unknown>> = [];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-create') {
        creates.push({ ...(payload || {}) });
        return { ok: true, job: { id: `job-${creates.length}`, status: 'running', batches: [], items: [], warnings: [] } };
      }
      if (action === 'ai/job-get') return jobViews.shift();
      if (action === 'ai/job-discard') return { ok: true };
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.openChatSession.mockResolvedValue(true);
    const onDone = vi.fn();
    // 宿主页面那样持有关闭状态：弹窗 onClose 后 open 落为 false。
    const Host = ({ reqs }: { reqs: RequirementCandidate[] }) => {
      const [open, setOpen] = React.useState(true);
      return (
        <AiGenerate
          open={open}
          lang="zh"
          t={t}
          versionId="v1"
          syncRequest={{ candidates: reqs }}
          onClose={() => setOpen(false)}
          onDone={onDone}
        />
      );
    };
    const oldRow: RequirementCandidate = {
      ...candidate, id: 'r2', code: 'REQ-002', title: '旧版登录', projectVersionId: 'v-old',
    };
    try {
      render(
        <ConfigProvider>
          <AntdApp>
            <Host reqs={[candidate, oldRow]} />
          </AntdApp>
        </ConfigProvider>,
      );
      // 组1 的系统会话一出现就交给对话面板，弹窗自动关闭。
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.openChatSession).toHaveBeenCalledTimes(1);
      expect(mocks.openChatSession).toHaveBeenCalledWith('sess-job-1');

      // 弹窗已关：组1 落定后照样续跑组2（不丢后续版本组），组2 不再打开 / 抢占对话面板。
      await vi.advanceTimersByTimeAsync(2100);
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      expect(creates.map((c) => c.projectVersionId)).toEqual(['v1', 'v-old']);

      // 组2 一次运行态轮询（不带会话 → 不交接）+ 一次落定。
      await vi.advanceTimersByTimeAsync(2100);
      await vi.advanceTimersByTimeAsync(2100);
      await vi.advanceTimersByTimeAsync(0);
      expect(jobViews).toEqual([]);
      expect(mocks.openChatSession).toHaveBeenCalledTimes(1);
      // 页面列表在面板后面照常回显：每组「轮询看到已写入条数变多」兜底刷新一次、落定再刷新一次。
      expect(onDone).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('tags every job read as server-driven so the server re-drives a job left without its runner', async () => {
    // 执行器异常退出 / 重启前遗留的 running 任务：服务端只在轮询带 driver 时才重新拉起执行器。
    vi.useFakeTimers();
    const reads: Array<Record<string, unknown>> = [];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-get') {
        reads.push({ ...(payload || {}) });
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    try {
      renderDialog();
      await vi.advanceTimersByTimeAsync(0);
      // 打开弹窗：恢复在途任务的那次读取（全量视图）。
      expect(reads).toHaveLength(1);
      expect(reads[0].summary).toBeUndefined();
      // 运行步的轮询读摘要。
      await vi.advanceTimersByTimeAsync(2100);
      expect(reads.length).toBeGreaterThanOrEqual(2);
      expect(reads[1].summary).toBe(true);
      expect(reads.every((payload) => payload.driver === 'server')).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows a batch stopped from the chat panel on the result step instead of staying in the generating step', async () => {
    // 用户在 AI 对话面板里停掉其中一条系统会话：服务端把该批次标成失败并写明原因，任务落定为
    // 部分完成——弹窗重开时直接给结果与原因，不再显示「生成中」。
    vi.useFakeTimers();
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action !== 'ai/job-get') throw new Error(`unexpected prepare: ${action}`);
      return {
        ok: true,
        job: {
          id: 'job-1', status: 'partial', applied: true, appliedCount: 2, applyError: '', truncated: false,
          batches: [
            { index: 0, status: 'done', requirementIds: ['r1'], error: '', itemCount: 2 },
            { index: 1, status: 'failed', requirementIds: ['r2'], error: '该回复已在 AI 对话中被停止。', itemCount: 0 },
          ],
          items: [], warnings: [],
          progress: { batchCount: 2, doneBatches: 1, failedBatches: 1, itemCount: 2 },
        },
      };
    });
    try {
      renderDialog();
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByText(t.aiPartial)).toBeTruthy();
      expect(screen.getByText('该回复已在 AI 对话中被停止。')).toBeTruthy();
      expect(screen.queryByText(t.aiGenerating)).toBeNull();
      expect(screen.getByRole('button', { name: /重试失败的 1 批/ })).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('leaves the generating step when a post-settle step throws', async () => {
    // 变更通知 / 需求侧确认 / 列表刷新都是尽力而为：它们出错不能让已落定的任务停在「生成中」
    // （落定那一刻轮询已经停了，留着就再也走不出去）。
    vi.useFakeTimers();
    mocks.acknowledgeRequirementChanges.mockRejectedValueOnce(
      new Error('requirements plugin unavailable'),
    );
    const settled = [
      { ok: true, job: { id: 'job-1', status: 'done', applied: true, appliedCount: 2, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r1'] }], items: [], warnings: [], progress: { itemCount: 1 } } },
      { ok: true, job: { id: 'job-1', status: 'done', applied: true, appliedCount: 2, applyError: '', truncated: false, batches: [{ index: 0, status: 'done', requirementIds: ['r1'] }], items: [{ id: 'c1', code: 'TC-0001', title: '登录成功' }], warnings: [], progress: { itemCount: 1 } } },
    ];
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], requirements: [], warnings: [], progress: {} } };
      }
      if (action === 'ai/job-get') return settled.shift();
      if (action === 'ai/job-discard') return { ok: true };
      throw new Error(`unexpected prepare: ${action}`);
    });
    const onDone = vi.fn(() => {
      throw new Error('list refresh failed');
    });
    try {
      renderDialog({ candidates: [candidate] }, onDone);
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(0);
      // 任务首轮即落定：照常走成功收尾（关闭），不留在「生成中」。
      expect(settled).toEqual([]);
      // 变更确认钉在任务自己的版本上（发起范围 v1），不随宿主版本范围漂移。
      expect(mocks.acknowledgeRequirementChanges).toHaveBeenCalledWith(['r1'], 'v1');
      expect(onDone).toHaveBeenCalled();
      // 弹窗在发起时已关闭一次（统一口径），落定收尾再关一次（把一键同步的候选清掉）。
      expect(mocks.closeSpy).toHaveBeenCalledTimes(2);
      expect(screen.queryByText(t.aiGenerating)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('pins job reads to the launching version when the host scope switches away mid-run', async () => {
    // 任务读取钉住创建版本：宿主版本范围切走后轮询仍按任务自己的版本查询——
    // 按实时作用域查询会查不到任务，弹窗被静默打回初始态（生成还在跑的「状态不同步」）。
    vi.useFakeTimers();
    const gets: Array<Record<string, unknown>> = [];
    mocks.prepare.mockImplementation(async (action: string, payload?: Record<string, unknown>) => {
      if (action === 'ai/job-get') {
        gets.push({ ...(payload || {}) });
        return {
          ok: true,
          job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [], progress: {} },
        };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    try {
      renderDialog({ candidates: [candidate] });
      await vi.advanceTimersByTimeAsync(0);
      expect(gets.length).toBeGreaterThanOrEqual(1);
      // 宿主版本范围切到 v2：在途任务的读取仍钉在 v1。
      updateScope({ versionId: 'v2' });
      await vi.advanceTimersByTimeAsync(1200);
      await vi.advanceTimersByTimeAsync(0);
      expect(gets.length).toBeGreaterThanOrEqual(2);
      for (const payload of gets) {
        expect(payload.projectVersionId).toBe('v1');
      }
    } finally {
      vi.useRealTimers();
      updateScope({ versionId: 'v1' });
    }
  });

  it('explains the reset when a poll finds no job row (replaced / gone)', async () => {
    // 行被同版本的新任务替换后轮询查空：停轮询回选择步，但带「被替换」说明——
    // 一键同步已不经弹窗（发起即离场），说明走 Toast；不再静默回初始态。
    vi.useFakeTimers();
    let poll = 0;
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        poll += 1;
        if (poll === 1) {
          return {
            ok: true,
            job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [], progress: {} },
          };
        }
        return { ok: true, job: null };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    try {
      renderDialog({ candidates: [candidate] });
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(300);
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByText(t.errorCodes.job_replaced)).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('answers a repeated identical sync with a hint instead of creating a second job', async () => {
    // 同一批需求的重复确认：任务仍在后台盯就不重复建任务（同版本新建即删旧行），
    // 提示去 AI 对话面板看进度。
    vi.useFakeTimers();
    let creates = 0;
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [], progress: {} } };
      }
      if (action === 'ai/job-create') {
        creates += 1;
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    let resend = { current: null as null | (() => void) };
    const Host = () => {
      const [reqs, setReqs] = React.useState([candidate]);
      resend.current = () => setReqs((prev) => [...prev]);
      return (
        <AiGenerate
          open={false}
          lang="zh"
          t={t}
          versionId="v1"
          syncRequest={reqs ? { candidates: reqs } : null}
          onClose={mocks.closeSpy}
          onDone={() => {}}
        />
      );
    };
    try {
      render(
        <ConfigProvider>
          <AntdApp>
            <Host />
          </AntdApp>
        </ConfigProvider>,
      );
      await vi.advanceTimersByTimeAsync(0);
      expect(creates).toBe(1);
      act(() => {
        resend.current?.();
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(screen.getByText(t.syncAlreadyRunning)).toBeTruthy();
      expect(creates).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('asks the host to bring the monitor dialog back when the chat drawer cannot open', async () => {
    // 发起即离场后面板打不开（没有对话权限 / 旧宿主）：请宿主把监视弹窗带回来，
    // 在途任务继续由后台轮询盯着。
    vi.useFakeTimers();
    const onHandoffFailed = vi.fn();
    mocks.prepare.mockImplementation(async (action: string) => {
      if (action === 'ai/job-get') {
        return {
          ok: true,
          job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [], chatSessions: [{ batchIndex: 0, sessionId: 'sess-1' }], progress: {} },
        };
      }
      if (action === 'ai/job-create') {
        return { ok: true, job: { id: 'job-1', status: 'running', batches: [], items: [], warnings: [] } };
      }
      throw new Error(`unexpected prepare: ${action}`);
    });
    mocks.openChatSession.mockResolvedValue(false);
    try {
      renderDialog({ candidates: [candidate] }, () => {}, onHandoffFailed);
      await vi.advanceTimersByTimeAsync(0);
      await vi.advanceTimersByTimeAsync(300);
      await vi.advanceTimersByTimeAsync(0);
      expect(mocks.openChatSession).toHaveBeenCalledWith('sess-1');
      expect(onHandoffFailed).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });
});
