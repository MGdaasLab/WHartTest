/**
 * 评审恢复的终态收敛（评审完成仍显示评审中的修复）：发起页关闭后，doc_review 心跳行在租期内
 * 会被 restorePageRuns 恢复成「评审中」；对话侧评审工具早已回写 review_job 终态（t-1135）时，
 * 恢复必须收敛——不恢复运行条目、删残留心跳行、记终态横幅（done / failed / cancelled）。
 * 终态早于心跳行最近续租（上一轮的残行）不收敛：新一轮评审仍在跑。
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

import {
  getHandoffFinished,
  listRunningDocReviewIds,
  restorePageRuns,
  runningEntry,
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

/** 存活 doc_review 心跳行（进度带任务，恢复得出运行条目）。 */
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

function terminalRow(docId: string, status: string, updatedAtMs: number, error = ""): Row {
  return {
    kind: 'review_job',
    runKey: 'review:' + docId + ':d1',
    status,
    progress: error ? { docId, error } : { docId },
    updatedAt: iso(updatedAtMs),
  };
}

beforeEach(() => {
  mocks.pageRuns.mockReset().mockResolvedValue({ runs: [], serverNow: NOW });
  mocks.deletePageRun.mockReset().mockResolvedValue({});
  mocks.savePageRun.mockReset().mockResolvedValue({});
});

describe('restorePageRuns 终态收敛', () => {
  it('review_job 已 done（晚于心跳续租）：不恢复「评审中」，删残留行并记 done 横幅', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [heartbeatRow('doc-1', NOW - 10_000), terminalRow('doc-1', 'done', NOW - 5_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-1');
    expect(runningEntry('doc-1')).toBeNull();
    expect(mocks.deletePageRun).toHaveBeenCalledWith('doc_review', 'doc-1');
    expect(getHandoffFinished('doc-1')?.status).toBe('done');
  });

  it('review_job failed：记 failed 横幅并带出可读错误', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [heartbeatRow('doc-2', NOW - 10_000), terminalRow('doc-2', 'failed', NOW - 4_000, '模型调用超时')],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(runningEntry('doc-2')).toBeNull();
    const done = getHandoffFinished('doc-2');
    expect(done?.status).toBe('failed');
    expect(done?.message).toBe('模型调用超时');
  });

  it('review_job 仍在 running：照旧恢复成「评审中」', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [heartbeatRow('doc-3', NOW - 10_000), terminalRow('doc-3', 'running', NOW - 5_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-3');
    expect(runningEntry('doc-3')?.restored).toBe(true);
    expect(getHandoffFinished('doc-3')).toBeNull();
  });

  it('终态早于心跳行续租（上一轮残行）：不收敛，仍恢复运行条目', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [heartbeatRow('doc-4', NOW - 10_000), terminalRow('doc-4', 'done', NOW - 120_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).toContain('doc-4');
    expect(getHandoffFinished('doc-4')).toBeNull();
    expect(mocks.deletePageRun).not.toHaveBeenCalledWith('doc_review', 'doc-4');
  });

  it('超过租期的孤儿心跳行照旧清理', async () => {
    mocks.pageRuns.mockResolvedValue({
      runs: [heartbeatRow('doc-5', NOW - 10 * 60_000)],
      serverNow: NOW,
    });
    await restorePageRuns();
    expect(listRunningDocReviewIds()).not.toContain('doc-5');
    expect(mocks.deletePageRun).toHaveBeenCalledWith('doc_review', 'doc-5');
  });
});