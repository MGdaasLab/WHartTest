import { afterEach, describe, expect, it, vi } from 'vitest';
import { installBridge, removeBridge, type BridgeFixture } from '../../test/mockBridge';
import { makePageRunFixture } from '../../test/pageRunsMock';
import {
  HandoffBusyError,
  buildHandoff,
  evaluateHandoffRuns,
  goalDraftFingerprint,
  goalSuggestRunKey,
  isHandoffBusy,
  locatorSuggestRunKey,
  pollHandoffResult,
} from './chatHandoff';

afterEach(() => {
  removeBridge();
});

const fastSleep = () => Promise.resolve();

describe('chatHandoff 范围钥匙（t-1209）', () => {
  it('目标建议钥匙：已存用例按 caseId；未保存草稿按内容指纹（djb2 8 位 hex）', () => {
    expect(goalSuggestRunKey('c1', { name: 'x' })).toBe('ui-goal-suggest:c1');
    const draft = { name: '全新用例', description: '描述', steps: [{ name: '打开页', action: 'goto', value: '/login' }] };
    const key = goalSuggestRunKey('', draft);
    expect(key).toMatch(/^ui-goal-suggest:draft:[0-9a-f]{8}$/);
    // 同内容同钥匙（天然去重），字段变化即换钥匙。
    expect(goalSuggestRunKey('', { ...draft })).toBe(key);
    expect(goalSuggestRunKey('', { ...draft, name: '改过' })).not.toBe(key);
  });

  it('草稿指纹：清洗单行、固定字段顺序、禁用标记参与', () => {
    const a = goalDraftFingerprint({ name: '名', steps: [{ name: 's1', action: 'click', disabled: false }] });
    // 字段内容换行被压成空格、禁用标记参与指纹。
    const b = goalDraftFingerprint({ name: '名 换行', steps: [{ name: 's1', action: 'click', disabled: true }] });
    expect(a).not.toBe(b);
    expect(goalDraftFingerprint({})).toBe('\n\n');
  });

  it('定位推荐钥匙：意图 + DOM 快照指纹，同输入同钥匙、快照差异换钥匙', () => {
    const key = locatorSuggestRunKey('提交按钮', '<button id=go />');
    expect(key).toMatch(/^ui-locator-suggest:[0-9a-f]{8}$/);
    expect(locatorSuggestRunKey('提交按钮', '<button id=go />')).toBe(key);
    expect(locatorSuggestRunKey('提交按钮', '')).not.toBe(key);
    expect(locatorSuggestRunKey('取消按钮', '<button id=go />')).not.toBe(key);
  });
});

describe('evaluateHandoffRuns（占位终态求值，纯函数）', () => {
  const row = (runKey: string, progress: Record<string, unknown>) => ({ kind: 'goal_suggest_job', runKey, status: 'running', progress, startedAt: '', updatedAt: '2026-01-01T00:00:00Z' });
  const pick = (progress: Record<string, unknown>) => {
    const goal = (progress.result as { goal?: unknown } | undefined)?.goal;
    return typeof goal === 'string' ? goal : null;
  };

  it('无 result 的 running 行 = 进行中；done + result = 完成；done 缺 result = 可读失败', () => {
    const runKey = 'ui-goal-suggest:c1';
    expect(evaluateHandoffRuns([], runKey, pick).outcome).toEqual({ state: 'gone' });
    const running = row(runKey, { stage: 'generate' });
    expect(evaluateHandoffRuns([running], runKey, pick)).toEqual({ done: false });
    const done = row(runKey, { status: 'done', result: { goal: '目标' } });
    expect(evaluateHandoffRuns([done], runKey, pick)).toEqual({ done: true, outcome: { state: 'done', result: '目标' } });
    const broken = row(runKey, { status: 'done', result: null });
    expect(evaluateHandoffRuns([broken], runKey, pick).outcome).toEqual({ state: 'error', message: '' });
  });

  it('error 终态透传可读错误；其它 runKey 的行互不干扰', () => {
    const runKey = 'k1';
    const failed = row('k1', { status: 'error', error: '模型没有生成有效的执行目标' });
    expect(evaluateHandoffRuns([failed], runKey, pick).outcome).toEqual({ state: 'error', message: '模型没有生成有效的执行目标' });
    const other = row('k2', { status: 'done', result: { goal: '别的' } });
    // 我们的行不在快照里（只剩别人的行）→ gone，别人回填的结果互不干扰。
    expect(evaluateHandoffRuns([other], runKey, pick)).toEqual({ done: true, outcome: { state: 'gone' } });
  });
});

describe('buildHandoff（占位 → openChat，页面自生成转交引用）', () => {
  it('成功路径：预检 → 原子占位（登记即带 handoffId）→ openChat 以 ref 传同一个值', async () => {
    const pageRuns = makePageRunFixture();
    const fixture: BridgeFixture = installBridge({ handlers: pageRuns.handlers as never });
    const result = await buildHandoff({ kind: 'goal_suggest_job', runKey: 'k1', prompt: 'P', progress: { caseId: 'c1' } });
    // 转交引用页面自生成：占位行登记时写 progress.handoffId，openChat 的 ref 传同一个值——
    // 会话 handoffRef 与占位行从出生起就是同一条链接（停止 / 出错时平台收口必然找得到这一行）。
    expect(result.runKey).toBe('k1');
    expect(result.handoffId).toMatch(/^handoff-/);
    const saves = fixture.invoke.mock.calls
      .map((call) => ({ action: call[0], payload: (call[2] || {}) as Record<string, unknown> }))
      .filter((call) => call.action === 'ai/page-run-save');
    expect(saves).toHaveLength(1);
    expect(saves[0].payload).toMatchObject({ kind: 'goal_suggest_job', runKey: 'k1', acquire: true });
    expect(saves[0].payload.progress).toMatchObject({ caseId: 'c1', handoffId: result.handoffId, handoffPending: true });
    expect(fixture.openChat).toHaveBeenCalledWith({ prompt: 'P', autoSend: true, ref: result.handoffId });
  });

  it('预检命中存活占位 → HandoffBusyError，不占位、不转交', async () => {
    const pageRuns = makePageRunFixture();
    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'k1', status: 'running', progress: { handoffPending: true }, startedAt: '', updatedAt: '' });
    const fixture: BridgeFixture = installBridge({ handlers: pageRuns.handlers as never });
    await expect(buildHandoff({ kind: 'goal_suggest_job', runKey: 'k1', prompt: 'P' })).rejects.toBeInstanceOf(HandoffBusyError);
    expect(pageRuns.rows.has('k1')).toBe(true);
    expect(fixture.openChat).not.toHaveBeenCalled();
  });

  it('acquire busy（竞态）→ HandoffBusyError；openChat 失败 → 如实抛错并撤掉占位', async () => {
    const pageRuns = makePageRunFixture();
    // page-runs 预检回空（模拟没看到），acquire 撞上存活行——竞态窗口由 busy 收口。
    const fixture: BridgeFixture = installBridge({
      handlers: {
        ...pageRuns.handlers,
        'ai/page-runs': () => ({ ok: true, runs: [], serverNow: '2026-01-01T00:00:00Z' }),
        'ai/page-run-save': (payload: Record<string, unknown>) => {
          if (payload.acquire === true && payload.runKey === 'k1') return { ok: true, created: false, busy: true, run: {} };
          return { ok: true, created: true, busy: false, run: {} };
        },
      } as never,
    });
    await expect(buildHandoff({ kind: 'goal_suggest_job', runKey: 'k1', prompt: 'P' })).rejects.toBeInstanceOf(HandoffBusyError);
    expect(fixture.openChat).not.toHaveBeenCalled();

    // openChat 宿主拒绝：占位撤掉，错误原样抛出。
    (window.PLUGIN_BRIDGE as unknown as { openChat: unknown }).openChat = vi.fn(async () => {
      throw new Error('host rejected');
    });
    await expect(buildHandoff({ kind: 'goal_suggest_job', runKey: 'k2', prompt: 'P' })).rejects.toThrow('host rejected');
    expect(fixture.invoke.mock.calls.some((call) => call[0] === 'ai/page-run-delete' && (call[2] as Record<string, unknown>).runKey === 'k2')).toBe(true);
  });
});

describe('pollHandoffResult（占位结果轮询）', () => {
  it('done：取回结果并删占位；error：透传可读错误并删占位；单次通道失败不收敛', async () => {
    const pageRuns = makePageRunFixture();
    installBridge({ handlers: pageRuns.handlers as never });
    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'k1', status: 'running', progress: { handoffPending: true }, startedAt: '', updatedAt: '' });
    let ticks = 0;
    const outcome = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'k1',
      pick: (progress) => {
        const goal = (progress.result as { goal?: unknown } | undefined)?.goal;
        return typeof goal === 'string' ? goal : null;
      },
      sleep: async () => {
        ticks += 1;
        if (ticks === 1) pageRuns.complete({ goal: '目标文本' });
      },
    });
    expect(outcome).toEqual({ state: 'done', result: '目标文本' });
    expect(pageRuns.rows.has('k1')).toBe(false);

    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'k2', status: 'running', progress: {}, startedAt: '', updatedAt: '' });
    let ticks2 = 0;
    const failed = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'k2',
      pick: () => null,
      sleep: async () => {
        ticks2 += 1;
        if (ticks2 === 1) pageRuns.fail('工具失败说明');
      },
    });
    expect(failed).toEqual({ state: 'error', message: '工具失败说明' });
  });

  it('gone / timeout / cancelled：行消失、超预算、外部取消分别收敛', async () => {
    const pageRuns = makePageRunFixture();
    installBridge({ handlers: pageRuns.handlers as never });
    const gone = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'missing',
      pick: () => null,
      sleep: fastSleep,
    });
    expect(gone).toEqual({ state: 'gone' });

    // 超预算：deadline（timeoutMs=0）先于任何轮询达成 → timeout，不删别人的行。
    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'k3', status: 'running', progress: {}, startedAt: '', updatedAt: '' });
    const timeout = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'k3',
      pick: () => null,
      timeoutMs: 0,
      sleep: fastSleep,
    });
    expect(timeout).toEqual({ state: 'timeout' });

    const cancelled = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'k4',
      pick: () => null,
      cancelled: () => true,
      sleep: fastSleep,
    });
    expect(cancelled).toEqual({ state: 'cancelled' });
  });

  it('轮询通道失败（page-runs 抛错）继续下一轮，恢复后取回结果', async () => {
    const pageRuns = makePageRunFixture();
    let failNext = true;
    const handlers = {
      ...pageRuns.handlers,
      'ai/page-runs': (payload: Record<string, unknown>) => {
        if (failNext) {
          failNext = false;
          throw new Error('transient');
        }
        return (pageRuns.handlers['ai/page-runs'] as (p: Record<string, unknown>) => unknown)(payload);
      },
    } as never;
    installBridge({ handlers });
    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'k5', status: 'running', progress: {}, startedAt: '', updatedAt: '' });
    let ticks = 0;
    const outcome = await pollHandoffResult<string>({
      kind: 'goal_suggest_job',
      runKey: 'k5',
      pick: (progress) => {
        const goal = (progress.result as { goal?: unknown } | undefined)?.goal;
        return typeof goal === 'string' ? goal : null;
      },
      sleep: async () => {
        ticks += 1;
        if (ticks === 1) pageRuns.complete({ goal: '恢复后的结果' });
      },
    });
    expect(outcome).toEqual({ state: 'done', result: '恢复后的结果' });
  });

  it('isHandoffBusy 只认 HandoffBusyError', () => {
    expect(isHandoffBusy(new HandoffBusyError())).toBe(true);
    expect(isHandoffBusy(new Error('x'))).toBe(false);
  });
});
