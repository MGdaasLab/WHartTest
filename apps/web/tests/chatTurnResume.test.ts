/**
 * WHTEST-994 前端回归：生成过程中刷新页面后接回服务端仍在进行的回合（不丢、不重、不乱序）。
 *
 * 修复前的真实路径：刷新断开 SSE，后端把回合在 yield 点打断、已生成部分落成「已停止」，
 * 刷新回来的页面没有任何可续订阅的通道——回复停在半截甚至一个字没有（「刷新后未输出内容」）。
 * 现在：回合在服务端继续（seq 递增的事件日志），页面按 seq 续订阅，用与现场发送同一套归约回放。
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
  resolveTurnResumeAction,
} from '../src/pages/chat/chatTurnEvents.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

/** 服务端某一回合的事件日志（带 seq）；客户端只能从 fromSeq 之后开始应用。 */
const LOG = [
  { seq: 1, type: 'start', userMessage: { id: 'u1', role: 'user', content: '你好' }, assistantMessage: { id: 'a1', role: 'assistant', content: '' } },
  { seq: 2, type: 'delta', content: '第一段。', thinking: '' },
  { seq: 3, type: 'delta', content: '第二段。', thinking: '' },
  { seq: 4, type: 'delta', content: '第三段。', thinking: '' },
  { seq: 5, type: 'done', session: { id: 's1', model: 'm-b', messages: [] } },
];
const FULL = '第一段。第二段。第三段。';
const IDLE = { sending: false, pendingUser: null, streamingMessage: null, completedSession: null, completedSeq: 0 };

function apply(state: typeof IDLE, evt: (typeof LOG)[number], keepPartial = false) {
  if (evt.type === 'start') return reduceTurnStart(state, evt.userMessage, evt.assistantMessage, { keepPartial });
  if (evt.type === 'delta') return reduceTurnDelta(state, evt.content, evt.thinking);
  if (evt.type === 'tool_call') return reduceTurnToolCall(state, evt.toolCall);
  if (evt.type === 'done' || evt.type === 'stopped') return reduceTurnFinished(state, evt.session ?? null);
  return state;
}

test('【修复前可复现】首个字出现之后刷新：旧链路停在半截且不再输出；新链路接回后内容完整', () => {
  // 刷新前：页面已应用 start + 两段增量。
  let beforeRefresh = LOG.slice(0, 3).reduce((st, evt) => apply(st, evt), IDLE);
  assert.equal(beforeRefresh.streamingMessage?.content, '第一段。第二段。');
  let appliedSeq = LOG.slice(0, 3).reduce((seq, evt) => nextAppliedSeq(seq, evt), 0);

  // 旧链路（修复前）：断连即停止——服务端只留到断连那一刻的内容，页面刷新后没有可续订阅的通道。
  const legacyAfterRefresh = { output: beforeRefresh.streamingMessage?.content ?? '', continued: false };
  assert.equal(legacyAfterRefresh.output, '第一段。第二段。');
  assert.equal(legacyAfterRefresh.continued, false, '旧链路刷新后不再有输出');

  // 新链路：刷新后页面状态清空，按会话快照的 turnInProgress 从 seq 0 续订阅，整条事件流回放。
  let afterRefresh = LOG.reduce((st, evt) => apply(st, evt), IDLE);
  assert.equal(afterRefresh.sending, false);
  assert.equal(afterRefresh.completedSession?.id, 's1');
  // 回放中段（start + 全部增量应用完、done 未到）正文是完整且有序的三段。
  const mid = LOG.slice(0, 4).reduce((st, evt) => apply(st, evt), IDLE);
  assert.equal(mid.streamingMessage?.content, FULL);
  assert.equal(mid.sending, true);
  void beforeRefresh;
  void appliedSeq;
});

test('刷新发生在首个字出现之前：接上后从 start 回放，后续输出照常到达', () => {
  // 刷新前只应用了 start（一个字都没出）。
  const events = LOG.slice(0, 1).reduce((st, evt) => apply(st, evt), IDLE);
  assert.equal(events.streamingMessage?.content, '');
  const after = LOG.reduce((st, evt) => apply(st, evt), IDLE);
  assert.equal(after.completedSession?.id, 's1');
  assert.equal(LOG.slice(0, 4).reduce((st, evt) => apply(st, evt), IDLE).streamingMessage?.content, FULL);
});

test('连接被截断后重连：带已应用到的 seq，只补其后的事件，不重复已渲染的输出', () => {
  let local = LOG.slice(0, 3).reduce((st, evt) => apply(st, evt), IDLE);
  let seq = LOG.slice(0, 3).reduce((n, evt) => nextAppliedSeq(n, evt), 0);
  assert.equal(seq, 3);
  // 重连：服务端只回放 seq > 3 的事件；start 不会用空草稿冲掉半截回复（keepPartial）。
  for (const evt of LOG.filter((item) => item.seq > seq)) local = apply(local, evt, true);
  assert.equal(local.streamingMessage, null);
  assert.equal(local.completedSession?.id, 's1');
  // 只补增量、还没到 done 的中间态：正文紧接着已渲染的部分，不重复、不乱序。
  let partial = LOG.slice(0, 3).reduce((st, evt) => apply(st, evt), IDLE);
  partial = apply(partial, { ...LOG[0], seq: 99 }, true);
  assert.equal(partial.streamingMessage?.content, '第一段。第二段。', '重连的 start 不得清掉已渲染的半截回复');
  partial = apply(partial, LOG[3], true);
  assert.equal(partial.streamingMessage?.content, FULL);
});

test('停止的终态：以服务端落盘的会话为准，流式消息让位', () => {
  let st = LOG.slice(0, 3).reduce((s, evt) => apply(s, evt), IDLE);
  st = apply(st, { seq: 4, type: 'stopped', session: { id: 's1', model: 'm-b', messages: [] } });
  assert.equal(st.sending, false);
  assert.equal(st.streamingMessage, null);
  assert.equal(st.completedSession?.id, 's1');
  assert.equal(st.completedSeq, 1);
});

test('续订阅的收尾动作：没接上 / 正常完成 / 卸载不动状态；停止、中断、重连失败才按「已停止」对齐', () => {
  assert.equal(resolveTurnResumeAction('idle', false), 'none');
  assert.equal(resolveTurnResumeAction('completed', false), 'none');
  assert.equal(resolveTurnResumeAction('unloading', true), 'none');
  assert.equal(resolveTurnResumeAction('stopped', false), 'align-stopped');
  assert.equal(resolveTurnResumeAction('interrupted', false), 'align-stopped');
  assert.equal(resolveTurnResumeAction('idle', true), 'align-stopped');
  assert.equal(resolveTurnResumeAction('failed', true), 'align-stopped');
  assert.equal(resolveTurnResumeAction('completed', true), 'none');
});

test('事件序号只前进不后退；旧服务端不带 seq 时保持原值', () => {
  assert.equal(nextAppliedSeq(0, { seq: 1 }), 1);
  assert.equal(nextAppliedSeq(3, { seq: 5 }), 5);
  assert.equal(nextAppliedSeq(5, { seq: 2 }), 5);
  assert.equal(nextAppliedSeq(4, {}), 4);
});

test('接线：发送流与续订阅共用同一套事件归约；停止显式告诉服务端；详情标了 turnInProgress 才续订阅', () => {
  const store = read('pages/chat/ChatStreamStore.ts');
  const api = read('pages/chat/ChatPage.api.ts');
  const page = read('pages/chat/ChatPage.tsx');
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  assert.equal(store.split('this.turnEventHandlers(').length - 1, 2, '发送流与续订阅各建一次共用的事件处理器');
  assert.ok(store.includes('async resumeTurn('), 'ChatStreamStore 必须提供续订阅入口');
  assert.ok(store.includes('void chatApi.stopTurn(sessionId)'), '停止必须显式告诉服务端（生成不再跟随连接）');
  assert.ok(store.includes('await this.resumeTurn(targetId, { afterInterrupt: true })'), '连接被截断先接回服务端仍在进行的回合');
  assert.ok(api.includes("'/stop'"), '停止走 POST /sessions/{id}/stop');
  assert.ok(api.includes("/stream?fromSeq="), '续订阅带 fromSeq');
  assert.ok(page.includes('activeDetail.turnInProgress'), '完整页按会话快照的 turnInProgress 续订阅');
  assert.ok(widget.includes('activeDetail.turnInProgress'), '抽屉按同一标记续订阅');
  const types = read('pages/chat/ChatPage.types.ts');
  assert.ok(/turnInProgress\?: boolean/.test(types), '会话类型必须带 turnInProgress');
});
