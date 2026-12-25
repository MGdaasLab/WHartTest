import { describe, expect, it } from 'vitest';
import {
  codeDocRunKey,
  docDiffRunKey,
  handoffSignalChanged,
  isArtifactLanded,
  isHandoffRun,
  parseCommitImpactRunKey,
  shouldClearHandoff,
} from './handoffRefresh';

/**
 * 转交占位收尾判定纯函数的正反例（t-1183）：
 * 首帧不触发、产物已落库→清、未落库→保持、畸形输入一律按未落库处理。
 */

const pendingRun = (progress: unknown = { handoffPending: true }) => ({
  kind: 'doc_diff',
  runKey: docDiffRunKey('doc1', 'v1', 'v2'),
  status: 'running',
  progress,
  startedAt: '',
  updatedAtMs: Date.now(),
});

describe('handoffSignalChanged（首帧不触发）', () => {
  it('上一值等于当前值（含挂载初值）不触发', () => {
    expect(handoffSignalChanged(0, 0)).toBe(false);
    expect(handoffSignalChanged(3, 3)).toBe(false);
  });

  it('信号递增触发', () => {
    expect(handoffSignalChanged(0, 1)).toBe(true);
    expect(handoffSignalChanged(1, 2)).toBe(true);
  });

  it('回退（理论外）也按变化处理，不做方向假设', () => {
    expect(handoffSignalChanged(2, 1)).toBe(true);
  });
});

describe('isHandoffRun（等待收尾的占位行）', () => {
  it('running + handoffPending 真值 → 是占位', () => {
    expect(isHandoffRun(pendingRun())).toBe(true);
    expect(isHandoffRun(pendingRun({ handoffPending: 1 }))).toBe(true);
  });

  it('标记已关闭 / 终态 / 缺 progress → 不是占位', () => {
    expect(isHandoffRun(pendingRun({ handoffPending: false }))).toBe(false);
    expect(isHandoffRun({ ...pendingRun(), status: 'done' })).toBe(false);
    expect(isHandoffRun(pendingRun(null))).toBe(false);
    expect(isHandoffRun(pendingRun({ other: true }))).toBe(false);
    expect(isHandoffRun(null)).toBe(false);
    expect(isHandoffRun('run')).toBe(false);
  });
});

describe('isArtifactLanded（产物是否落库）', () => {
  it('doc_diff：非空分析文本 → 已落库；空文本 / 缺分析 → 未落库', () => {
    expect(isArtifactLanded('doc_diff', { analysis: { text: '结论…' } })).toBe(true);
    expect(isArtifactLanded('doc_diff', { analysis: { text: '   ' } })).toBe(false);
    expect(isArtifactLanded('doc_diff', { analysis: null })).toBe(false);
    expect(isArtifactLanded('doc_diff', {})).toBe(false);
    expect(isArtifactLanded('doc_diff', null)).toBe(false);
  });

  it('compare_align：带报告的对照记录 → 已落库；无报告 → 未落库', () => {
    expect(isArtifactLanded('compare_align', { comparison: { report: { summary: 's' } } })).toBe(true);
    expect(isArtifactLanded('compare_align', { comparison: { report: null } })).toBe(false);
    expect(isArtifactLanded('compare_align', { comparison: {} })).toBe(false);
    expect(isArtifactLanded('compare_align', { comparison: 'x' })).toBe(false);
  });

  it('commit_impact：缓存命中带分析 → 已落库；未命中缓存 → 未落库', () => {
    expect(isArtifactLanded('commit_impact', { cached: true, analysis: { content: 'c' } })).toBe(true);
    expect(isArtifactLanded('commit_impact', { cached: false, analysis: { content: 'c' } })).toBe(false);
    expect(isArtifactLanded('commit_impact', { cached: true })).toBe(false);
    expect(isArtifactLanded('commit_impact', { cached: true, analysis: 'x' })).toBe(false);
  });

  it('code_doc：ready 且正文非空 → 已落库；none / stale / empty / 正文空 → 未落库', () => {
    expect(isArtifactLanded('code_doc', { status: 'ready', doc: { content: '# 差异说明…' } })).toBe(true);
    expect(isArtifactLanded('code_doc', { status: 'ready', doc: { content: '   ' } })).toBe(false);
    expect(isArtifactLanded('code_doc', { status: 'ready', doc: null })).toBe(false);
    expect(isArtifactLanded('code_doc', { status: 'none', doc: null })).toBe(false);
    expect(isArtifactLanded('code_doc', { status: 'stale', doc: { content: 'old' } })).toBe(false);
    expect(isArtifactLanded('code_doc', { status: 'empty', doc: null })).toBe(false);
    expect(isArtifactLanded('code_doc', null)).toBe(false);
  });

  it('未知类别一律按未落库处理', () => {
    expect(isArtifactLanded('review_job', { analysis: { text: 'x' } })).toBe(false);
  });
});

describe('shouldClearHandoff（该不该清）', () => {
  it('占位行 + 已落库 → 清', () => {
    expect(shouldClearHandoff('doc_diff', pendingRun(), { analysis: { text: 'ok' } })).toBe(true);
  });

  it('占位行 + 未落库 → 保持', () => {
    expect(shouldClearHandoff('doc_diff', pendingRun(), { analysis: null })).toBe(false);
    expect(shouldClearHandoff('commit_impact', pendingRun(), { cached: false })).toBe(false);
  });

  it('非占位行即使读到产物也不清（已由正常回读路径负责）', () => {
    expect(shouldClearHandoff('doc_diff', pendingRun({ handoffPending: false }), { analysis: { text: 'ok' } })).toBe(false);
    expect(shouldClearHandoff('doc_diff', { ...pendingRun(), status: 'done' }, { analysis: { text: 'ok' } })).toBe(false);
  });

  // 跃迁沿一次性（t-1383 回归钉住）：pending → landed 在沿上触发一次收尾；closeHandoffPending
  // 把 progress.handoffPending 写回 false 后，之后的每一拍 20s 轮询读到同一份落库产物也只是
  // 普通回读，不再重复触发重拉（页面据此避免轮询风暴）。
  describe('跃迁沿一次性收尾（清完同一产物不再触发）', () => {
    const landedProbes: Array<[string, unknown]> = [
      ['doc_diff', { analysis: { text: '结论…' } }],
      ['compare_align', { comparison: { report: { summary: 's' } } }],
      ['commit_impact', { cached: true, analysis: { content: 'c' } }],
      ['code_doc', { status: 'ready', doc: { content: '# 差异说明…' } }],
    ];

    for (const [kind, probe] of landedProbes) {
      it(`${kind}：沿上触发一次；handoffPending 关闭后同一产物不重复触发`, () => {
        const run = { ...pendingRun(), kind };
        expect(shouldClearHandoff(kind, run, probe)).toBe(true);
        const closed = {
          ...run,
          progress: { ...(run.progress as Record<string, unknown>), handoffPending: false },
        };
        expect(shouldClearHandoff(kind, closed, probe)).toBe(false);
        expect(shouldClearHandoff(kind, { ...closed, status: 'done' }, probe)).toBe(false);
      });
    }
  });

  it('compare_align 重新对照：旧报告 updatedAt 早于本次 startedAt 时不清占位，新报告落库后才清', () => {
    const run = {
      ...pendingRun(),
      kind: 'compare_align',
      startedAt: '2026-12-24T12:00:00Z',
    };
    expect(
      shouldClearHandoff('compare_align', run, {
        comparison: { updatedAt: '2026-12-24T11:59:00Z', report: { summary: '旧报告' } },
      }),
    ).toBe(false);
    expect(
      shouldClearHandoff('compare_align', run, {
        comparison: { updatedAt: '2026-12-24T12:00:05Z', report: { summary: '新报告' } },
      }),
    ).toBe(true);
  });
});

describe('parseCommitImpactRunKey', () => {
  it('标准键（提交键含 id:/name: 冒号前缀）可拆出提交键与版本对', () => {
    expect(parseCommitImpactRunKey('commit:id:repo1@abc123:base->target')).toEqual({
      commitKey: 'id:repo1@abc123',
      basePvId: 'base',
      targetPvId: 'target',
    });
    expect(parseCommitImpactRunKey('commit:name:origin/main@abc123:p1->p2')).toEqual({
      commitKey: 'name:origin/main@abc123',
      basePvId: 'p1',
      targetPvId: 'p2',
    });
  });

  it('畸形键返回 null（调用方跳过、不猜）', () => {
    expect(parseCommitImpactRunKey('')).toBe(null);
    expect(parseCommitImpactRunKey('doc_diff:doc1:v1:v2')).toBe(null);
    expect(parseCommitImpactRunKey('commit:noseparator')).toBe(null);
    expect(parseCommitImpactRunKey('commit:key:')).toBe(null);
    expect(parseCommitImpactRunKey('commit:key:nopair')).toBe(null);
    expect(parseCommitImpactRunKey('commit:key:->target')).toBe(null);
    expect(parseCommitImpactRunKey('commit:key:base->')).toBe(null);
    expect(parseCommitImpactRunKey(null)).toBe(null);
  });
});
