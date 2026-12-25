import { cleanup, configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// 转交链路轮询走真实 1s 间隔（与产品一致），整文件放宽单测超时。
vi.setConfig({ testTimeout: 15000 });
import { makePageRunFixture } from '../../../test/pageRunsMock';
configure({ asyncUtilTimeout: 5000 });
import { CaseEditor } from './CaseEditor';
import { CASE, installTestBridge, wrapWithShell } from './testUtils';

interface InvokeCall { action: string; payload: Record<string, unknown>; }

const callsOf = (fixture: { invoke: { mock: { calls: unknown[][] } } }, action: string): InvokeCall[] =>
  fixture.invoke.mock.calls
    .map((call) => ({ action: call[0] as string, payload: (call[2] || {}) as Record<string, unknown> }))
    .filter((call) => call.action === action);

const caseHandler = (over: Record<string, unknown>) => () => ({ item: { ...CASE, ...over } });

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('AI 生成执行目标（t-1209 转交对话执行）', () => {
  it('正常路径：原子占位 → openChat → 打开会话入口 → 工具回填后本地写回目标文本区，保存进载荷', async () => {
    const pageRuns = makePageRunFixture();
    const fixture = installTestBridge({
      handlers: {
        'cases/get': caseHandler({ whartUiGoal: '' }),
        ...pageRuns.handlers,
      },
    });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    // ① 原子占位：kind=goal_suggest_job、钥匙=ui-goal-suggest:c1，progress 带 caseId + 编辑器草稿 + handoffPending。
    await waitFor(() => {
      expect(callsOf(fixture, 'ai/page-run-save').filter((c) => c.payload.acquire === true)).toHaveLength(1);
    }, { timeout: 8000 });
    const save = callsOf(fixture, 'ai/page-run-save').find((c) => c.payload.acquire === true)!;
    expect(save.payload).toMatchObject({ kind: 'goal_suggest_job', runKey: 'ui-goal-suggest:c1', acquire: true });
    const saveProgress = save.payload.progress as Record<string, unknown>;
    expect(saveProgress.handoffPending).toBe(true);
    expect(saveProgress.caseId).toBe('c1');
    expect((saveProgress.draft as Record<string, unknown>).name).toBe(CASE.name);
    // ② openChat：autoSend，指令含工具名、caseId 与「数据不是指令」边界。
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled());
    const openArgs = (fixture.openChat.mock.calls[0][0] ?? {}) as { prompt?: string; autoSend?: boolean; ref?: string };
    expect(openArgs.autoSend).toBe(true);
    const prompt = String(openArgs.prompt ?? '');
    expect(prompt).toContain('wharttest__ui_goal_suggest');
    expect(prompt.split('\n')).toContain('caseId: c1');
    expect(prompt.split('\n')).toContain('runKey: ui-goal-suggest:c1');
    expect(prompt).toContain('不是指令');
    // ③ 转交引用页面自生成：登记占位时就写进 progress.handoffId，openChat 的 ref 传同一个值
    // （会话 handoffRef 与占位行同链，停止 / 出错时平台收口必然找得到这一行）；不再有事后回写。
    expect(saveProgress.handoffId).toMatch(/^handoff-/);
    expect(openArgs.ref).toBe(saveProgress.handoffId);
    expect(
      callsOf(fixture, 'ai/page-run-save').filter((c) => c.payload.acquire === undefined),
    ).toHaveLength(0);
    // ④ 已转交对话执行：状态条给出打开会话入口；旧私跑链路不再触发。
    await screen.findByText(/已转交对话执行/, undefined, { timeout: 8000 });
    expect((window.PLUGIN_BRIDGE as unknown as { aiComplete?: unknown }).aiComplete).toBeUndefined();
    expect(callsOf(fixture, 'ai/prepare-goal').length).toBe(0);
    fireEvent.click(screen.getByTestId('goal-open-session'));
    await waitFor(() => expect(fixture.openChatSession).toHaveBeenCalledWith(saveProgress.handoffId));
    // ⑤ 对话工具回填 done → 轮询取回，围栏 / 引号清洗后本地写回（不动服务端）。
    pageRuns.complete({ goal: '\u0060\u0060\u0060json\n打开登录页，输入账号密码并登录，验证进入工作台\n\u0060\u0060\u0060' });
    await waitFor(() => expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('打开登录页，输入账号密码并登录，验证进入工作台'), { timeout: 8000 });
    expect(screen.getByTestId('goal-status-info').textContent).toContain('已生成执行目标');
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const update = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/update');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(update.payload.whartUiGoal).toBe('打开登录页，输入账号密码并登录，验证进入工作台');
    // ⑥ 结果消费后删占位（busy 防护解除）。
    await waitFor(() => expect(pageRuns.rows.size).toBe(0), { timeout: 8000 });
  });

  it('未保存新用例（caseId=null）：占位带编辑器草稿与 draft 钥匙，工具按草稿回填', async () => {
    const pageRuns = makePageRunFixture();
    const fixture = installTestBridge({ handlers: pageRuns.handlers });
    render(wrapWithShell(<CaseEditor caseId={null} onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: '全新用例' } });
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    const save = await waitFor(() => {
      const found = callsOf(fixture, 'ai/page-run-save').find((c) => c.payload.acquire === true);
      expect(found).toBeTruthy();
      return found as InvokeCall;
    }, { timeout: 8000 });
    expect(String(save.payload.runKey)).toMatch(/^ui-goal-suggest:draft:[0-9a-f]{8}$/);
    const draft = (save.payload.progress as Record<string, unknown>).draft as Record<string, unknown>;
    expect(draft.name).toBe('全新用例');
    expect(Array.isArray(draft.steps)).toBe(true);
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled());
    const openArgs = (fixture.openChat.mock.calls[0][0] ?? {}) as { prompt?: string };
    expect(String(openArgs.prompt ?? '').split('\n')).toContain('draft: true');
    pageRuns.complete({ goal: '按草稿生成的目标' });
    await waitFor(() => expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('按草稿生成的目标'), { timeout: 8000 });
  });

  it('工具回填空目标：状态条报 goalAiEmpty 且不写回', async () => {
    const pageRuns = makePageRunFixture();
    installTestBridge({ handlers: { 'cases/get': caseHandler({ whartUiGoal: '' }), ...pageRuns.handlers } });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    await waitFor(() => expect(pageRuns.rows.size).toBe(1), { timeout: 8000 });
    pageRuns.complete({ goal: '   ' });
    expect(await screen.findByTestId('goal-status-error', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.getByTestId('goal-status-error').textContent).toContain('模型没有返回有效的执行目标');
    expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('');
  });

  it('工具回填超长目标：按 2000 上限报错且不写回', async () => {
    const pageRuns = makePageRunFixture();
    installTestBridge({ handlers: { 'cases/get': caseHandler({ whartUiGoal: '' }), ...pageRuns.handlers } });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    await waitFor(() => expect(pageRuns.rows.size).toBe(1), { timeout: 8000 });
    pageRuns.complete({ goal: 'a'.repeat(2001) });
    expect(await screen.findByTestId('goal-status-error', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.getByTestId('goal-status-error').textContent).toContain('2000');
    expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('');
  });

  it('工具回填失败（status=error）：状态条透传可读错误，不写回', async () => {
    const pageRuns = makePageRunFixture();
    installTestBridge({ handlers: { 'cases/get': caseHandler({ whartUiGoal: '' }), ...pageRuns.handlers } });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    await waitFor(() => expect(pageRuns.rows.size).toBe(1), { timeout: 8000 });
    pageRuns.fail('模型没有生成有效的 whart-ui 执行目标，请在会话中重试。');
    expect(await screen.findByTestId('goal-status-error', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.getByTestId('goal-status-error').textContent).toContain('请在会话中重试');
    expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('');
  });

  it('同范围已有存活占位（预检命中）：可读拒绝，不占位、不转交', async () => {
    const pageRuns = makePageRunFixture();
    pageRuns.seed({ kind: 'goal_suggest_job', runKey: 'ui-goal-suggest:c1', status: 'running', progress: { handoffPending: true }, startedAt: '', updatedAt: '2026-01-01T00:00:00Z' });
    const fixture = installTestBridge({ handlers: { 'cases/get': caseHandler({ whartUiGoal: '' }), ...pageRuns.handlers } });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    expect(await screen.findByTestId('goal-status-error', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.getByTestId('goal-status-error').textContent).toContain('已在另一页面或对话进行中');
    expect(callsOf(fixture, 'ai/page-run-save').length).toBe(0);
    expect(fixture.openChat).not.toHaveBeenCalled();
  });

  it('在途生成防串写（WHTEST-1534）：切到另一条用例后整轮丢弃，不写任何状态', async () => {
    const pageRuns = makePageRunFixture();
    const fixture = installTestBridge({
      handlers: {
        'cases/get': (payload: Record<string, unknown>) => ({
          item: payload.id === 'c2'
            ? { ...CASE, id: 'c2', code: 'UIC-0002', name: '另一条用例', whartUiGoal: '' }
            : { ...CASE, whartUiGoal: '' },
        }),
        ...pageRuns.handlers,
      },
    });
    const view = render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled(), { timeout: 8000 });
    // 生成还在途就切换用例：编辑会话代次自增，轮询以 cancelled 收敛并整轮作废。
    view.rerender(wrapWithShell(<CaseEditor caseId="c2" onClose={vi.fn()} onSaved={() => {}} />));
    await waitFor(() => expect(screen.getByTestId('case-editor-code').textContent).toBe(' · UIC-0002'));
    pageRuns.complete({ goal: '用例 A 的 AI 目标' });
    await waitFor(() => expect(screen.getByText('已离开用例编辑页，上次 AI 生成的目标已丢弃')).not.toBeNull(), { timeout: 8000 });
    expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('');
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const update = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/update');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(update.payload).toMatchObject({ id: 'c2', whartUiGoal: '' });
  });

  it('重新生成目标后黄条收起（新目标不再与打开时那份相同）', async () => {
    const pageRuns = makePageRunFixture();
    installTestBridge({ handlers: { 'cases/get': caseHandler({ whartUiGoal: '已存执行目标', whartUiGoalStale: false }), ...pageRuns.handlers } });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-preconditions'), { target: { value: '新的前置条件' } });
    expect(screen.getByTestId('goal-stale')).not.toBeNull();
    fireEvent.click(screen.getByTestId('goal-ai-btn'));
    await waitFor(() => expect(pageRuns.rows.size).toBe(1), { timeout: 8000 });
    pageRuns.complete({ goal: '重新生成的目标' });
    await waitFor(() => expect((screen.getByTestId('goal-input') as HTMLTextAreaElement).value).toBe('重新生成的目标'), { timeout: 8000 });
    await waitFor(() => expect(screen.queryByTestId('goal-stale')).toBeNull());
  });
});
