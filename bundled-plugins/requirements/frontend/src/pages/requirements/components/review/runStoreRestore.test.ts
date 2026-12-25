/**
 * 「评审中」的占位恢复（切项目 / 关发起页回来不丢徽标）：发起页销毁后 doc_review 心跳随页面
 * 一起停更，恢复口径补上 review_job 转交占位——对话侧工具在维度收齐前持续回写续租（t-1135），
 * 评审仍在对话里跑时该行保持存活。live 即恢复成只读 restored 条目；终态 / 超过租期不恢复；
 * 重拉（挂载 / projectId 切换）时旧恢复条目随占位收敛清除，对话侧续租推进则刷新租期时钟。
 * 挂载 / 切项目重拉的接线守卫见 apps/web/tests/requirementsReviewRunningRestore.test.ts。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { mocks } = vi.hoisted(() => ({
  mocks: {
    pageRuns: vi.fn(),
    deletePageRun: vi.fn(),
    savePageRun: vi.fn(),
  },
}));

vi.mock('../../api', () => ({
  api: {
    pageRuns: mocks.pageRuns,
    deletePageRun: mocks.deletePageRun,
    savePageRun: mocks.savePageRun,
    getDocReview: vi.fn(async () => ({})),
    listReviewDimensions: vi.fn(async () => ({ items: [] })),
  },
}));

vi.mock('../../../../api', () => ({
  openChat: vi.fn(),
  errMsg: (err: unknown) => String(err),
  formatAiError: vi.fn(),
}));

import { openChat } from '../../../../api';
import { getCopy } from '../../../../i18n';
import { api } from '../../api';
import analysisHandoff from '../../utils/analysisHandoff';
import {
  dismissHandoffFinished,
  getHandoffFinished,
  isReviewRunning,
  listRunningDocReviewIds,
  refreshHandoffRuns,
  restorePageRuns,
  runningEntry,
  startDocAiReview,
  type UiBridge,
} from './runStore';

interface Row {
  kind: string;
  runKey: string;
  status?: string;
  progress?: Record<string, unknown>;
  startedAt?: string;
  updatedAt?: string;
}

const NOW = Date.now();
const iso = (ms: number) => new Date(ms).toISOString();

/** 存活 review_job 转交占位（progress 带 docId；对话侧续租中，心跳行已随发起页销毁过期）。 */
function handoffRow(docId: string, runKey: string, updatedAtMs: number): Row {
  return {
    kind: 'review_job',
    runKey,
    status: 'running',
    progress: { docId, handoffId: 'handoff-1', dimensionIds: ['d1', 'd2'] },
    startedAt: iso(updatedAtMs - 30_000),
    updatedAt: iso(updatedAtMs),
  };
}

/** 存活 doc_review 心跳行（进度带任务，恢复得出带任务明细的运行条目）。 */
function heartbeatRow(docId: string, updatedAtMs: number): Row {
  return {
    kind: 'doc_review',
    runKey: docId,
    status: 'running',
    progress: { tasks: [{ id: 'd1', name: '维度', description: '', status: 'queued' }], concurrency: 3 },
    startedAt: iso(updatedAtMs - 60_000),
    updatedAt: iso(updatedAtMs),
  };
}

beforeEach(() => {
  mocks.pageRuns.mockReset().mockResolvedValue({ runs: [], serverNow: NOW });
  mocks.deletePageRun.mockReset().mockResolvedValue({});
  mocks.savePageRun.mockReset().mockResolvedValue({});
});

describe('restorePageRuns 转交占位恢复', () => {
  it('review_job 仍存活（心跳行已过期不在场）：恢复成只读 restored 条目', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [handoffRow('doc-1', 'review:doc-1:d1_d2', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-1');
    const entry = runningEntry('doc-1');
    expect(entry?.restored).toBe(true);
    expect(entry?.handedOff).toBe(true);
    expect(entry?.handoffRunKey).toBe('review:doc-1:d1_d2');
    expect(entry?.tasks).toEqual([]);
    expect(getHandoffFinished('doc-1')).toBeNull();
    // 恢复条目不在本页执行：不回写占位、不删任何行
    expect(mocks.savePageRun).not.toHaveBeenCalled();
    expect(mocks.deletePageRun).not.toHaveBeenCalled();
  });

  it('超过租期的孤儿占位不恢复', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [handoffRow('doc-2', 'review:doc-2:d1', NOW - 10 * 60_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-2');
    expect(runningEntry('doc-2')).toBeNull();
  });

  it('终态（done）占位不恢复成「评审中」', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [{ ...handoffRow('doc-3', 'review:doc-3:d1', NOW - 10_000), status: 'done' }],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-3');
    expect(runningEntry('doc-3')).toBeNull();
  });

  it('心跳行仍在场时照旧恢复带任务明细的条目（占位行不覆盖它）', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [handoffRow('doc-4', 'review:doc-4:d1', NOW - 10_000), heartbeatRow('doc-4', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-4');
    expect(runningEntry('doc-4')?.tasks).toHaveLength(1);
  });

  it('projectId 切换重拉：旧恢复条目随占位消失收敛，新项目占位恢复', async () => {
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-5', 'review:doc-5:d1', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-5');
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-6', 'review:doc-6:d1', NOW - 8_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-5');
    expect(listRunningDocReviewIds()).toContain('doc-6');
    expect(mocks.pageRuns).toHaveBeenCalledTimes(2);
  });

  it('对话侧续租推进后重拉：刷新恢复条目的租期时钟（到期重查跟上续租）', async () => {
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-7', 'review:doc-7:d1', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(runningEntry('doc-7')?.persistedUpdatedAtMs).toBe(NOW - 10_000);
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-7', 'review:doc-7:d1', NOW - 4_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(runningEntry('doc-7')?.persistedUpdatedAtMs).toBe(NOW - 4_000);
    expect(listRunningDocReviewIds()).toContain('doc-7');
  });

  it('评审收尾（done 回写）后重拉：恢复条目随占位终态收敛清除', async () => {
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-8', 'review:doc-8:d1', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-8');
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [{ ...handoffRow('doc-8', 'review:doc-8:d1', NOW - 2_000), status: 'done' }],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-8');
    expect(runningEntry('doc-8')).toBeNull();
  });
});

describe('refreshHandoffRuns：转交回合结束（会话被停止）后占位被平台收口，重读即收敛', () => {
  const ui: UiBridge = {
    lang: 'zh',
    copy: getCopy('zh'),
    toast: vi.fn(),
    docName: () => '文档',
  };

  /** 发起页上的评审转交：登记 handed-off 条目 + review_job 占位 + doc_review 心跳行。 */
  async function handOffReview(docId: string): Promise<string> {
    vi.mocked(api.listReviewDimensions).mockResolvedValue({
      ok: true,
      dimensions: [{ id: 'd1', name: '完整性', description: '', enabled: true }],
    });
    vi.mocked(openChat).mockResolvedValue({ handoffId: 'handoff-1' });
    await startDocAiReview({ docId, ui });
    expect(isReviewRunning(docId)).toBe(true);
    return analysisHandoff.runKey('review', [docId, 'd1']);
  }

  it('评审工具从不处理取消：此前「评审中」靠页面心跳一直活着；现在平台收口占位行，重读即撤下并给出原因', async () => {
    mocks.pageRuns.mockResolvedValue({ runs: [], serverNow: NOW });
    const runKey = await handOffReview('doc-20');

    // 平台在转交回合结束时收口（ai/page-run-settle）：review_job 占位成 cancelled + 可读原因。
    mocks.pageRuns.mockResolvedValue({
      runs: [
        {
          kind: 'review_job',
          runKey,
          status: 'cancelled',
          progress: { docId: 'doc-20', handoffId: 'handoff-1', error: '对话已停止，本次任务未完成，可重新发起。' },
          startedAt: iso(Date.now() - 30_000),
          updatedAt: iso(Date.now()),
        },
      ],
      serverNow: Date.now(),
    });
    await refreshHandoffRuns();

    expect(isReviewRunning('doc-20')).toBe(false);
    expect(getHandoffFinished('doc-20')).toMatchObject({
      status: 'cancelled',
      message: '对话已停止，本次任务未完成，可重新发起。',
    });
    // 心跳行随条目一起撤掉：本页不再续租，别的页面也不会把它恢复成「评审中」。
    expect(mocks.deletePageRun).toHaveBeenCalledWith('doc_review', 'doc-20');
    dismissHandoffFinished('doc-20');
  });

  it('回合还在跑（占位仍 running）：重读不改变任何状态', async () => {
    mocks.pageRuns.mockResolvedValue({ runs: [], serverNow: NOW });
    const runKey = await handOffReview('doc-21');
    mocks.pageRuns.mockResolvedValue({
      runs: [handoffRow('doc-21', runKey, Date.now())],
      serverNow: Date.now(),
    });
    await refreshHandoffRuns();
    expect(isReviewRunning('doc-21')).toBe(true);
    expect(getHandoffFinished('doc-21')).toBeNull();
    expect(mocks.deletePageRun).not.toHaveBeenCalledWith('doc_review', 'doc-21');
  });

  it('别的页面恢复出来的只读条目：占位成终态后重拉即清除', async () => {
    mocks.pageRuns.mockResolvedValueOnce({
      runs: [handoffRow('doc-22', 'review:doc-22:d1', NOW - 10_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(runningEntry('doc-22')?.restored).toBe(true);
    mocks.pageRuns.mockResolvedValue({
      runs: [{ ...handoffRow('doc-22', 'review:doc-22:d1', NOW - 2_000), status: 'cancelled' }],
      serverNow: NOW,
    });
    await refreshHandoffRuns();
    expect(runningEntry('doc-22')).toBeNull();
    expect(listRunningDocReviewIds()).not.toContain('doc-22');
  });
});
