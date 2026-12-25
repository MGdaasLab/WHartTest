/**
 * 回合在模型并发闸门外排队（queued 事件）的前端回归：
 * - 排队位置是流式消息上的纯前端瞬态字段（ChatMessage.queueAhead），由 queued 事件写入、不落库；
 * - 只在首个输出之前有意义：正文 / 思考 / 工具卡任一到达即清掉，生成行回到「正在生成回复...」；
 * - ahead = null（闸门已准入、不再排队）：同一个事件 / 处理器 / 归约清掉排队位置，本来没在排队时不触发重渲染；
 * - 排队不算输出：开场占位照常显示、只换文案，不动收尾判定（receivedOutput）；
 * - 完整对话页与快捷对话抽屉共用 ChatActivitySection，同一份文案。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  reduceTurnDelta,
  reduceTurnQueued,
  reduceTurnStart,
  reduceTurnToolCall,
  type TurnStreamState,
} from '../src/pages/chat/chatTurnEvents.ts';
import { CHAT_ACTIVITY_COPY } from '../src/pages/chat/chatActivity.ts';
import { hasStreamOutput, shouldMergeStreamingMessage } from '../src/pages/chat/chatMessageList.ts';
import type { ChatToolCall } from '../src/pages/chat/ChatPage.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

const IDLE: TurnStreamState = {
  sending: false,
  pendingUser: null,
  streamingMessage: null,
  completedSession: null,
  completedSeq: 0,
};

const USER = { id: 'u1', role: 'user', content: '拆一下' } as const;
const ASSISTANT = { id: 'a1', role: 'assistant', content: '' } as const;

const RUNNING_CARD: ChatToolCall = { name: '需求拆解', status: 'running', toolCallId: 'tc-1' };

function startState(): TurnStreamState {
  return reduceTurnStart(IDLE, USER, ASSISTANT);
}

test('queued：首个输出之前把排队位置挂到流式消息上，位置变化时更新', () => {
  let state = startState();
  assert.equal('queueAhead' in (state.streamingMessage ?? {}), false, 'start 的草稿不带排队字段');
  state = reduceTurnQueued(state, 3);
  assert.equal(state.streamingMessage?.queueAhead, 3);
  state = reduceTurnQueued(state, 1);
  assert.equal(state.streamingMessage?.queueAhead, 1, '位置变化时覆盖');
  state = reduceTurnQueued(state, 0);
  assert.equal(state.streamingMessage?.queueAhead, 0, '轮到自己（ahead=0）同样记下，文案改说模型繁忙');
  // 其余字段与发送态原样保留。
  assert.equal(state.streamingMessage?.id, 'a1');
  assert.equal(state.streamingMessage?.content, '');
  assert.equal(state.sending, true);
});

test('queued：没有流式消息时是空操作（start 之前到达不炸、不凭空造消息）', () => {
  const next = reduceTurnQueued(IDLE, 2);
  assert.equal(next, IDLE, '原样返回同一个状态引用');
  assert.equal(next.streamingMessage, null);
  assert.equal(reduceTurnQueued(IDLE, null), IDLE, 'ahead=null 同样是空操作');
});

test('queued ahead=null（闸门已准入）：清掉排队位置回到默认文案；没在排队时原样返回同一个状态对象', () => {
  const queued = reduceTurnQueued(startState(), 2);
  assert.equal(queued.streamingMessage?.queueAhead, 2);
  const cleared = reduceTurnQueued(queued, null);
  assert.equal('queueAhead' in (cleared.streamingMessage ?? {}), false, '排队字段被删掉');
  assert.equal(cleared.streamingMessage?.id, 'a1');
  assert.equal(cleared.streamingMessage?.content, '');
  assert.equal(cleared.sending, true, '发送态保留：回合仍在生成，只是不再排队');
  assert.notEqual(cleared, queued, '有排队态时产生新状态，store 广播一次换回默认文案');
  // 本来就没在排队（start 的草稿 / 已有输出）：返回同一个状态对象，store 不广播、不重渲染。
  const idle = startState();
  assert.equal(reduceTurnQueued(idle, null), idle);
  const withContent = reduceTurnDelta(idle, '已开始', '');
  assert.equal(reduceTurnQueued(withContent, null), withContent);
  // 清掉之后再收到数字位置（再次排队）照常生效。
  assert.equal(reduceTurnQueued(cleared, 1).streamingMessage?.queueAhead, 1);
});

test('queued：已有输出（正文 / 思考 / 工具卡）后不再写排队位置', () => {
  const withContent = reduceTurnDelta(startState(), '已开始', '');
  assert.equal(reduceTurnQueued(withContent, 2), withContent, '已有正文：忽略 queued');
  const withThinking = reduceTurnDelta(startState(), '', '想一想');
  assert.equal(reduceTurnQueued(withThinking, 2), withThinking, '已有思考：忽略 queued');
  const withTool = reduceTurnToolCall(startState(), RUNNING_CARD);
  assert.equal(reduceTurnQueued(withTool, 2), withTool, '已有工具卡：忽略 queued');
  // 空增量不算输出：仍然可以进入排队。
  const hollow = reduceTurnDelta(startState(), '', '');
  assert.equal(reduceTurnQueued(hollow, 2).streamingMessage?.queueAhead, 2);
});

test('queued：位置归一为非负整数，非有限数按 0', () => {
  const state = startState();
  assert.equal(reduceTurnQueued(state, 2.7).streamingMessage?.queueAhead, 2);
  assert.equal(reduceTurnQueued(state, -5).streamingMessage?.queueAhead, 0);
  assert.equal(reduceTurnQueued(state, Number.NaN).streamingMessage?.queueAhead, 0);
  assert.equal(reduceTurnQueued(state, Number.POSITIVE_INFINITY).streamingMessage?.queueAhead, 0);
});

test('首个输出到达即清掉排队位置：正文增量 / 思考增量 / 工具卡；空增量不清', () => {
  const queued = reduceTurnQueued(startState(), 2);
  assert.equal(queued.streamingMessage?.queueAhead, 2);
  // 空增量（心跳）不算输出：排队提示保留。
  const hollow = reduceTurnDelta(queued, '', '');
  assert.equal(hollow.streamingMessage?.queueAhead, 2);
  // 正文到达。
  const byContent = reduceTurnDelta(queued, '第一个字', '');
  assert.equal('queueAhead' in (byContent.streamingMessage ?? {}), false, '正文到达后字段被删掉');
  assert.equal(byContent.streamingMessage?.content, '第一个字');
  // 思考到达。
  const byThinking = reduceTurnDelta(queued, '', '想一想');
  assert.equal('queueAhead' in (byThinking.streamingMessage ?? {}), false, '思考到达后字段被删掉');
  assert.equal(byThinking.streamingMessage?.thinking, '想一想');
  // 工具卡到达。
  const byTool = reduceTurnToolCall(queued, RUNNING_CARD);
  assert.equal('queueAhead' in (byTool.streamingMessage ?? {}), false, '工具卡到达后字段被删掉');
  assert.equal(byTool.streamingMessage?.toolCalls?.length, 1);
  // 没排过队的回合：增量与工具事件不会凭空带上该字段。
  assert.equal('queueAhead' in (reduceTurnDelta(startState(), 'x', '').streamingMessage ?? {}), false);
  assert.equal('queueAhead' in (reduceTurnToolCall(startState(), RUNNING_CARD).streamingMessage ?? {}), false);
});

test('排队不算输出：不并入 keyed 列表，开场占位照常显示（只换文案）', () => {
  const queued = { id: 'a1', content: '', queueAhead: 3 } as const;
  assert.equal(hasStreamOutput(queued), false);
  assert.equal(shouldMergeStreamingMessage(queued), false, '排队中的空消息仍是开场占位，不并入列表');
});

test('排队文案 zh / en 成对：有位置报前面还有几个，无位置只说模型繁忙；默认生成文案不变', () => {
  assert.equal(CHAT_ACTIVITY_COPY.zh.queued(3), '排队中 · 前面还有 3 个');
  assert.equal(CHAT_ACTIVITY_COPY.zh.queued(1), '排队中 · 前面还有 1 个');
  assert.equal(CHAT_ACTIVITY_COPY.zh.queued(0), '模型繁忙，排队中...');
  assert.equal(CHAT_ACTIVITY_COPY.en.queued(3), 'Queued · 3 ahead');
  assert.equal(CHAT_ACTIVITY_COPY.en.queued(1), 'Queued · 1 ahead');
  assert.equal(CHAT_ACTIVITY_COPY.en.queued(0), 'Model busy, queued...');
  assert.equal(CHAT_ACTIVITY_COPY.zh.generating, '正在生成回复...');
  assert.equal(CHAT_ACTIVITY_COPY.en.generating, 'Generating reply...');
});

test('接线（源级断言）：SSE 分发 → store 归约 → 两处消息区把排队位置交给生成状态行', () => {
  // 归约叶子模块保持零运行时依赖（只允许 import type）。
  const events = read('pages/chat/chatTurnEvents.ts');
  assert.doesNotMatch(events, /^import (?!type\b)/m, 'chatTurnEvents 只允许 import type');
  assert.match(events, /export function reduceTurnQueued<S extends TurnStreamState>\(state: S, ahead: number \| null\): S/, '导出 reduceTurnQueued（ahead 允许 null = 已准入）');
  assert.match(events, /if \(ahead === null\) \{\s*if \(!\('queueAhead' in prev\)\) return state;\s*const next: ChatMessage = \{ \.\.\.prev \};\s*delete next\.queueAhead;/, 'null 删掉排队字段；本来没在排队时原样返回同一个状态对象');
  assert.match(events, /if \(contentDelta \|\| thinkingDelta\) delete next\.queueAhead;/, '非空增量清掉排队字段');
  assert.match(events, /delete next\.queueAhead;\s*return \{ \.\.\.state, streamingMessage: next \};/, '工具事件清掉排队字段');

  const types = read('pages/chat/ChatPage.types.ts');
  assert.match(types, /queueAhead\?: number;/, 'ChatMessage 增加可选 queueAhead（前端瞬态字段）');

  const api = read('pages/chat/ChatPage.api.ts');
  assert.match(api, /onQueued\?: \(ahead: number \| null\) => void;/, '流处理器增加 onQueued（ahead 允许 null）');
  assert.match(api, /ahead\?: number \| null;/, '原始 SSE 事件类型增加 ahead（允许 null）');
  assert.match(
    api,
    /else if \(evt\.type === 'queued'\) \{[\s\S]*?handlers\.onQueued\?\.\(typeof evt\.ahead === 'number' \? evt\.ahead : evt\.ahead === null \? null : 0\);\s*\} else if \(evt\.type === 'done'/,
    'queued 事件分发给 onQueued：数字原样、null 透传、缺省 / 非数按 0；直接接在 done 之前',
  );
  assert.match(api, /evt\.ahead === null \? null : 0/, 'ahead=null（已准入）原样透传给归约，不当成 0');
  const dispatch = api.slice(api.indexOf('function dispatchChatStreamEvent('), api.indexOf('export const chatApi'));
  const queuedBranch = dispatch.indexOf("evt.type === 'queued'");
  assert.ok(
    dispatch.indexOf("evt.type === 'tool_progress'") < queuedBranch &&
      queuedBranch < dispatch.indexOf("evt.type === 'done'"),
    'queued 分支在 tool_progress 之后、done 之前',
  );
  assert.doesNotMatch(dispatch, /receivedOutput\s*=/, '分发层不给 receivedOutput 赋值（排队不算输出）');

  const store = read('pages/chat/ChatStreamStore.ts');
  assert.match(store, /^import \{[\s\S]*?\breduceTurnQueued,[\s\S]*?\} from '\.\/chatTurnEvents';/m, 'store 从叶子模块引入 reduceTurnQueued');
  assert.match(
    store,
    /onQueued: \(ahead\) => \{\s*this\.patchState\(targetId, \(state\) => reduceTurnQueued\(state, ahead\)\);\s*\},/,
    'onQueued 与 onStart 同走即时 patchState（不走增量合并通道），也不碰 receivedOutput',
  );

  const section = read('pages/chat/ChatActivitySection.tsx');
  assert.match(section, /queueAhead\?: number \| null;/, 'ChatActivitySection 增加 queueAhead');
  assert.match(section, /<span>\{text \?\? copy\.generating\}<\/span>/, '缺省仍是默认生成文案');
  assert.match(
    section,
    /text=\{queueAhead != null \? copy\.queued\(queueAhead\) : undefined\}/,
    '排队时生成行换成排队文案',
  );

  const full = read('pages/chat/ChatPage.messages.tsx');
  assert.match(full, /\{sending && !streamHasOutput \? \(/, '完整页开场占位的显示条件不变（排队不算输出）');
  assert.match(full, /queueAhead=\{streamingMessage\?\.queueAhead \?\? null\}/, '完整对话页开场占位传入排队位置');
  const quick = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(quick, /\{sending && !hasStreamOutput \? \(/, '快捷对话开场占位的显示条件不变（排队不算输出）');
  assert.match(quick, /queueAhead=\{streamingMessage\?\.queueAhead \?\? null\}/, '快捷对话开场占位传入排队位置');
});
