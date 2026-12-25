/**
 * 工具执行期进度心跳（tool_progress）前端回归：
 * - 进度文本挂到进行中的工具卡上（同一张卡只保留最新一条）。
 * - 未知 toolCallId 不炸（落成新卡，状态机不破）。
 * - 断线重连回放（重复 / 乱序进度、start 重放）容忍，收尾仍按终态落定。
 * - 运行中的工具卡留在执行过程串行步骤里（生成阶段展开可见），完成后被结果卡按 id 替换并清掉进度。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  nextAppliedSeq,
  reduceTurnDelta,
  reduceTurnFinished,
  reduceTurnStart,
  reduceTurnToolCall,
  upsertToolCallList,
} from '../src/pages/chat/chatTurnEvents.ts';
import {
  TOOL_PROGRESS_COPY,
  isRunningToolCall,
  splitToolCallsForActivity,
} from '../src/pages/chat/chatActivity.ts';
import type { ChatToolCall } from '../src/pages/chat/ChatPage.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const IDLE = { sending: false, pendingUser: null, streamingMessage: null, completedSession: null, completedSeq: 0 };

const START = {
  seq: 1,
  type: 'start',
  userMessage: { id: 'u1', role: 'user', content: '拆一下' },
  assistantMessage: { id: 'a1', role: 'assistant', content: '' },
} as const;

const RUNNING_CARD: ChatToolCall = {
  name: '需求拆解',
  badge: '执行中',
  status: 'running',
  tool: 'wharttest__requirement_generate',
  toolCallId: 'tc-1',
};

function progressCard(text: string, toolCallId = "tc-1"): ChatToolCall {
  return { ...RUNNING_CARD, toolCallId, progressText: text };
}

function startState() {
  return reduceTurnStart(IDLE, START.userMessage, START.assistantMessage);
}

test('进度文本挂到运行中的工具卡上：同一张卡只保留最新一条', () => {
  let state = startState();
  state = reduceTurnToolCall(state, RUNNING_CARD);
  state = reduceTurnToolCall(state, progressCard('拆解中 第 1/2 批（模块「登录」）'));
  state = reduceTurnToolCall(state, progressCard('拆解中 第 2/2 批（模块「订单」）'));
  const calls = state.streamingMessage?.toolCalls ?? [];
  assert.equal(calls.length, 1);
  assert.equal(calls[0].status, 'running');
  assert.equal(calls[0].progressText, '拆解中 第 2/2 批（模块「订单」）');
});

test('未知 toolCallId 不炸：安全落成新卡', () => {
  let state = startState();
  assert.doesNotThrow(() => {
    state = reduceTurnToolCall(state, progressCard('正在分析提交 a1b2c3d（repo-1）', 'tc-unknown'));
  });
  const calls = state.streamingMessage?.toolCalls ?? [];
  assert.equal(calls.length, 1, '未知 id 的进度落成独立新卡，不污染既有状态');
  assert.equal(calls[0].toolCallId, 'tc-unknown');
});

test('完成后结果卡按 toolCallId 替换运行卡，并清掉进度文本', () => {
  let state = startState();
  state = reduceTurnToolCall(state, RUNNING_CARD);
  state = reduceTurnToolCall(state, progressCard('正在写入需求库…'));
  state = reduceTurnToolCall(state, {
    ...RUNNING_CARD,
    status: 'done',
    badge: '已完成',
    output: '已生成并保存 3 条需求',
  });
  const calls = state.streamingMessage?.toolCalls ?? [];
  assert.equal(calls.length, 1, '结果卡替换运行卡，不重复');
  assert.equal(calls[0].status, 'done');
  assert.equal(calls[0].progressText, undefined, '进度文本被结果卡清掉');
});

test('upsertToolCallList 直接合并时同样清掉不带进度的旧进度', () => {
  const list = upsertToolCallList([RUNNING_CARD], progressCard('进行中'));
  assert.equal(list[0].progressText, '进行中');
  const merged = upsertToolCallList(list, { ...RUNNING_CARD, status: 'done' });
  assert.equal(merged[0].progressText, undefined);
});

test('断线重连回放容忍：重复进度 / 乱序进度 / start 重放后状态机仍收敛', () => {
  const log: Array<Record<string, unknown>> = [
    START as unknown as Record<string, unknown>,
    { seq: 2, type: 'tool_call', toolCall: RUNNING_CARD },
    { seq: 3, type: 'tool_progress', toolCall: progressCard('拆解中 第 1/2 批（模块「登录」）') },
    { seq: 4, type: 'delta', content: '', thinking: '思考中…' },
    { seq: 5, type: 'tool_progress', toolCall: progressCard('正在写入需求库…') },
    { seq: 6, type: 'tool_call', toolCall: { ...RUNNING_CARD, status: 'done', badge: '已完成', output: '完成' } },
    { seq: 7, type: 'done', session: { id: 's1', model: 'm-b', messages: [] } },
  ];
  const apply = (state: typeof IDLE, evt: Record<string, unknown>) => {
    if (evt.type === 'start') return reduceTurnStart(state, START.userMessage, START.assistantMessage);
    if (evt.type === 'delta') return reduceTurnDelta(state, String(evt.content || ''), String(evt.thinking || ''));
    if (evt.type === 'tool_call' || evt.type === 'tool_progress')
      return reduceTurnToolCall(state, evt.toolCall as ChatToolCall);
    if (evt.type === 'done' || evt.type === 'stopped')
      return reduceTurnFinished(state, (evt.session as { id: string } | null) ?? null);
    return state;
  };
  let state = IDLE;
  let seq = 0;
  const drive = (events: Array<Record<string, unknown>>) => {
    for (const evt of events) {
      assert.doesNotThrow(() => {
        state = apply(state, evt);
        seq = nextAppliedSeq(seq, evt as { seq?: number });
      });
    }
  };
  // 中段（工具完成、回合未结束）：结果卡替换运行卡、旧进度已清掉。
  drive(log.slice(0, 6));
  assert.equal(seq, 6);
  const midCalls = state.streamingMessage?.toolCalls ?? [];
  assert.equal(midCalls.length, 1, '重复进度合并进同一张卡，结果卡按 id 替换');
  assert.equal(midCalls[0].status, 'done');
  assert.equal(midCalls[0].progressText, undefined);
  // 断连重连：服务端从更早位置重发（重复进度 / delta 幂等），再重放 done 收敛终态。
  drive([...log.slice(2, 6), ...log.slice(6)]);
  assert.equal(seq, 7);
  assert.equal(state.sending, false);
  assert.equal(state.streamingMessage, null);
  assert.notEqual(state.completedSession, null);
});

test('运行中的工具卡留在执行过程串行步骤中；审批卡单独常显', () => {
  const calls: ChatToolCall[] = [
    RUNNING_CARD,
    { name: '子智能体 · 评审', status: 'running', toolCallId: 'tc-2' },
    { name: '需求查询', status: 'done', badge: '已完成', toolCallId: 'tc-3' },
    { name: '需求拆解', status: 'error', badge: '异常', toolCallId: 'tc-4' },
    { name: '敏感操作', status: 'pending_approval', approvalId: 'apr-1', toolCallId: 'tc-5' },
  ];
  const { approvalCards, stepCards } = splitToolCallsForActivity(calls);
  assert.deepEqual(approvalCards.map((c) => c.toolCallId), ['tc-5'], '只有审批卡常显');
  assert.deepEqual(
    stepCards.map((c) => c.toolCallId),
    ['tc-1', 'tc-2', 'tc-3', 'tc-4'],
    '过程步骤保持原执行顺序（运行中 / 已完成 / 异常都在串行线里）',
  );
  assert.equal(isRunningToolCall(RUNNING_CARD), true);
  assert.equal(isRunningToolCall({ ...RUNNING_CARD, status: 'done' }), false);
});

test('进度行新文案 zh / en 成对', () => {
  assert.equal(TOOL_PROGRESS_COPY.zh?.label, '进行中');
  assert.equal(TOOL_PROGRESS_COPY.en?.label, 'Running');
});

test('ChatPage.api 与工具卡渲染接线（源级断言）', () => {
  const api = read('pages/chat/ChatPage.api.ts');
  assert.match(api, /tool_progress/, 'SSE 分发识别 tool_progress 事件');
  assert.match(api, /progressText/, "进度文本随事件透传给工具卡");
  const card = read('pages/chat/ChatApprovalActions.tsx');
  assert.match(card, /chat-tool-progress/, '工具卡内渲染进度行');
  assert.match(card, /TOOL_PROGRESS_COPY/, '进度行文案走双语词典');
  const types = read('pages/chat/ChatPage.types.ts');
  assert.match(types, /progressText\?/, "ChatToolCall 增加可选 progressText");
});