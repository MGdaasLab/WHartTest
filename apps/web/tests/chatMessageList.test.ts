import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  hasStreamOutput,
  isMessageStreaming,
  mergeStreamingMessage,
  resolveSessionDetail,
  shouldMergeStreamingMessage,
} from '../src/pages/chat/chatMessageList.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

interface Msg {
  id: string;
  content?: string;
}

/** 镜像 ChatPluginDraftCard.extractDraftPreviews 的契约：工具输出 JSON 里的 draftPreview.draftId（同 draftId 去重）。 */
function draftIdsOf(msg: Msg & { toolCalls?: Array<{ output?: string }> }): string[] {
  const ids = new Set<string>();
  for (const call of msg.toolCalls ?? []) {
    if (!call.output || !call.output.includes('draftPreview')) continue;
    const parsed = JSON.parse(call.output) as { draftPreview?: { draftId?: string } };
    if (parsed.draftPreview?.draftId) ids.add(parsed.draftPreview.draftId);
  }
  return [...ids];
}

/** 模拟 React 按 key 的列表 reconcile：返回每个 key 所在的槽位序号。 */
function keySlots(messages: readonly Msg[]): Map<string, number> {
  return new Map(messages.map((msg, idx) => [msg.id, idx]));
}

test('WHTEST-770: streaming message joins the keyed list so completion reuses the row in place (no draft-preview iframe remount)', () => {
  const persisted: Msg[] = [
    { id: 'u1', content: ' earlier question' },
    { id: 'a1', content: 'earlier answer' },
  ];
  const pendingUser: Msg = { id: 'u2', content: 'build me a plugin' };
  const streaming: Msg = { id: 'a2', content: 'developing…' };

  // 流式进行中：用户消息在前、流式回复在后，同处一个 keyed 列表。
  const duringStream = mergeStreamingMessage([...persisted, pendingUser], streaming);
  assert.deepEqual(
    duringStream.map((m) => m.id),
    ['u1', 'a1', 'u2', 'a2'],
  );

  // 流式结束：streamingMessage 置空、会话详情落库（同 id），列表 key 与槽位完全不变 ——
  // React 原地复用消息行，草稿预览卡与其 T2 iframe 不卸载重建，预览不闪动。
  const completed: Msg[] = [
    ...persisted,
    { id: 'u2', content: 'build me a plugin' },
    { id: 'a2', content: 'done' },
  ];
  const afterDone = mergeStreamingMessage(completed, null);
  assert.deepEqual(keySlots(duringStream), keySlots(afterDone));
  assert.equal(afterDone[3].content, 'done');
});

test('WHTEST-770: old two-slot layout moved the assistant key across completion (the remount that flickered)', () => {
  // 对照旧实现：消息列表是一个 keyed 数组子节点，流式消息是数组之外的兄弟插槽。
  // React 按「父插槽 + key」reconcile：完成时流式行从兄弟插槽卸载、再在数组里重新挂载，
  // 即使扁平 DOM 顺序看起来没变，组件实例也被销毁重建（预览 iframe 随之重载闪动）。
  const persisted: Msg[] = [{ id: 'u1' }, { id: 'a1' }];
  const streaming: Msg = { id: 'a2' };
  const slotOf = (list: readonly Msg[], id: string, inList: boolean) =>
    inList ? `list:${keySlots(list).get(id)}` : 'streaming-slot';

  const oldListDuring = persisted.filter((m) => m.id !== streaming.id);
  const oldListAfter = [...persisted, { id: 'u2' }, { id: 'a2' }];
  assert.equal(slotOf(oldListDuring, 'a2', false), 'streaming-slot');
  assert.equal(slotOf(oldListAfter, 'a2', true), 'list:3');
  assert.notEqual(slotOf(oldListDuring, 'a2', false), slotOf(oldListAfter, 'a2', true));

  // 新实现：流式行就在 keyed 数组里，完成前后同一父插槽同一 key —— 原地复用。
  const newDuring = mergeStreamingMessage([...persisted, { id: 'u2' }], streaming);
  const newAfter = mergeStreamingMessage(oldListAfter, null);
  assert.equal(slotOf(newDuring, 'a2', true), slotOf(newAfter, 'a2', true));
});

test('WHTEST-770: mergeStreamingMessage replaces an already-persisted same-id message in place (approval resume / mid-stream refetch)', () => {
  const persisted: Msg[] = [
    { id: 'u1' },
    { id: 'a1', content: 'persisted copy' },
    { id: 'u2' },
  ];
  const live: Msg = { id: 'a1', content: 'live copy' };
  const merged = mergeStreamingMessage(persisted, live);
  assert.deepEqual(
    merged.map((m) => m.id),
    ['u1', 'a1', 'u2'],
  );
  assert.equal(merged[1], live);
  assert.equal(merged.length, persisted.length);
});

test('WHTEST-770: mergeStreamingMessage appends unknown streaming id and keeps the original list when idle', () => {
  const persisted: Msg[] = [{ id: 'u1' }, { id: 'a1' }];
  const streaming: Msg = { id: 'a2' };
  assert.deepEqual(
    mergeStreamingMessage(persisted, streaming).map((m) => m.id),
    ['u1', 'a1', 'a2'],
  );
  // 无流式消息时原样返回（同一引用，避免无谓的列表重建）。
  assert.equal(mergeStreamingMessage(persisted, null), persisted);
  assert.equal(mergeStreamingMessage(persisted, undefined), persisted);
  assert.deepEqual(mergeStreamingMessage([], streaming).map((m) => m.id), ['a2']);
});

test('WHTEST-787: approval-resume completion renders the not-yet-applied completedSession in the same commit (no preview unmount)', () => {
  // 复现路径：validate_and_test 触发审批 → 点允许续流 → 工具输出带 draftPreview、内联预览卡出现 → onDone。
  // store 在 onDone 的同一次 patchState 里置空 streamingMessage 并写下 completedSession（ChatStreamStore.onDone），
  // 页面把 completedSession 写进 detail 却要等被动 effect——中间这一次提交若仍画旧 detail，就回退到审批暂停时的
  // 持久化副本（工具输出「等待人工审批…」不含 draftPreview，turns.py），预览卡与 iframe 被卸载、effect 落 detail 后重建。
  type ToolMsg = Msg & { toolCalls?: Array<{ status: string; output?: string }> };
  const draftOutput = JSON.stringify({ ok: true, draftPreview: { draftId: 'draft-1', previewUrl: '/p' } });
  const pauseOutput = '等待人工审批…';
  const S = 'session-1';
  const appliedSeqBefore = 7; // 上一次完成已应用到 detail
  const detailAtPause = { id: S, messages: [
    { id: 'u1', content: 'q1' },
    { id: 'a1', content: 'r1' },
    { id: 'u2', content: 'build me a plugin' },
    { id: 'a2', content: '', toolCalls: [{ status: 'pending_approval', output: pauseOutput }] },
  ] } as { id: string; messages: ToolMsg[] };
  const streamedA2: ToolMsg = { id: 'a2', content: '', toolCalls: [{ status: 'done', output: draftOutput }] };
  const completed = { id: S, messages: [
    ...detailAtPause.messages.slice(0, 3),
    { id: 'a2', content: 'done', toolCalls: [{ status: 'done', output: draftOutput }] },
  ] } as { id: string; messages: ToolMsg[] };

  // 与 ChatMessages / QuickChatWidget 渲染期完全一致的推导：数据源 → 并交流式消息。
  const render = ({
    activeId,
    detail,
    completedSession,
    applied,
    completedSeq,
    streamingMessage,
  }: {
    activeId: string | null;
    detail: { id: string; messages: ToolMsg[] } | null;
    completedSession: { id: string; messages: ToolMsg[] } | null;
    applied: { id: string | null; seq: number };
    completedSeq: number;
    streamingMessage: ToolMsg | null;
  }) => {
    const hasStreamOutput = Boolean(
      streamingMessage && (streamingMessage.content || streamingMessage.toolCalls?.length),
    );
    const source = resolveSessionDetail({ activeId, detail, completedSession, applied, completedSeq });
    const rows = mergeStreamingMessage(source?.messages ?? [], hasStreamOutput ? streamingMessage : null);
    return { rows, draftIds: rows.flatMap((row) => draftIdsOf(row)) };
  };

  // 提交 0：续流进行中，预览卡已出现。
  const duringStream = render({
    activeId: S,
    detail: detailAtPause,
    completedSession: detailAtPause,
    applied: { id: S, seq: appliedSeqBefore },
    completedSeq: appliedSeqBefore,
    streamingMessage: streamedA2,
  });

  // 提交 1：store onDone 原子置空 streamingMessage + 落 completedSession；detail 与 applied ref 都还是旧的。
  const onDoneCommit = render({
    activeId: S,
    detail: detailAtPause,
    completedSession: completed,
    applied: { id: S, seq: appliedSeqBefore },
    completedSeq: appliedSeqBefore + 1,
    streamingMessage: null,
  });

  // 提交 2：被动 effect 把 completedSession 写进 detail、ref 记下已消费的 seq。
  const afterEffect = render({
    activeId: S,
    detail: completed,
    completedSession: completed,
    applied: { id: S, seq: appliedSeqBefore + 1 },
    completedSeq: appliedSeqBefore + 1,
    streamingMessage: null,
  });

  // 三次提交里 a2 行都在同一个槽位、同一个 key，且预览卡从未消失：React 原地复用行与预览卡，iframe 不卸载重建。
  for (const commit of [duringStream, onDoneCommit, afterEffect]) {
    assert.deepEqual(commit.rows.map((m) => m.id), ['u1', 'a1', 'u2', 'a2']);
    assert.deepEqual(commit.draftIds, ['draft-1']);
  }
  assert.equal(onDoneCommit.rows[3].content, 'done');
  assert.equal(afterEffect.rows, completed.messages);

  // 对照：MR !244 的实现只画 detail，提交 1 回退到审批暂停时的旧副本——预览卡消失（这就是闪动的那一帧）。
  const oldSource = detailAtPause.id === S ? detailAtPause : null;
  const oldCommit = mergeStreamingMessage(oldSource.messages, null);
  assert.deepEqual(oldCommit.flatMap((m) => draftIdsOf(m)), []);
});

test('WHTEST-787: resolveSessionDetail keeps detail semantics outside the pending-completion commit', () => {
  const S = 'session-1';
  const detail = { id: S, messages: [{ id: 'a1' }] };
  const completed = { id: S, messages: [{ id: 'a1' }, { id: 'a2' }] };

  // 尚未消费的完成态：同会话且 completedSeq 超前 → 直接给 completedSession。
  assert.equal(
    resolveSessionDetail({ activeId: S, detail, completedSession: completed, applied: { id: S, seq: 1 }, completedSeq: 2 }),
    completed,
  );
  // 已消费（effect 已落 detail）：仍以 detail 为准，detail.reload() 拿到更新的副本时不会被旧的 completedSession 盖掉。
  assert.equal(
    resolveSessionDetail({ activeId: S, detail, completedSession: completed, applied: { id: S, seq: 2 }, completedSeq: 2 }),
    detail,
  );
  // 切换会话那一次提交 ref 仍记着上一个会话：不算「尚未消费」，按原逻辑只画归属当前会话的 detail（不闪现 completedSession）。
  assert.equal(
    resolveSessionDetail({ activeId: S, detail: { id: 'other', messages: [] }, completedSession: completed, applied: { id: 'other', seq: 0 }, completedSeq: 2 }),
    null,
  );
  // 完成态属于别的会话 / 没有当前会话 / 没有完成态：都回退到 detail 规则。
  assert.equal(
    resolveSessionDetail({ activeId: S, detail, completedSession: { id: 'other', messages: [] }, applied: { id: S, seq: 1 }, completedSeq: 2 }),
    detail,
  );
  assert.equal(resolveSessionDetail({ activeId: null, detail, completedSession: completed, applied: { id: null, seq: 0 }, completedSeq: 1 }), null);
  assert.equal(resolveSessionDetail({ activeId: S, detail, completedSession: null, applied: { id: S, seq: 1 }, completedSeq: 2 }), detail);
  assert.equal(resolveSessionDetail({ activeId: S, detail: null, completedSession: undefined, applied: { id: S, seq: 0 }, completedSeq: 0 }), null);
});

test('WHTEST-770: both chat renderers merge the streaming row into the keyed list instead of a separate slot', () => {
  const chatMessagesSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.messages.tsx'), 'utf-8');
  const quickWidgetSrc = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf-8');
  const quickMessagesSrc = fs.readFileSync(
    path.join(webSrc, 'host/quickchat/QuickChatWidget.messages.tsx'),
    'utf-8',
  );

  // 两处都经同一个纯函数把流式消息并入 keyed 列表。
  assert.match(chatMessagesSrc, /mergeStreamingMessage\(/);
  assert.match(quickWidgetSrc, /mergeStreamingMessage\(/);

  // 不再把流式消息渲染在列表之外的独立插槽（旧写法会因完成时换插槽而重挂预览 iframe）。
  assert.doesNotMatch(chatMessagesSrc, /message=\{streamingMessage\}/);
  assert.doesNotMatch(quickMessagesSrc, /msg=\{streamingMessage\}/);

  // 流式标记按行推导：完成时同一行原地转为非流式，而不是换一行。
  assert.match(chatMessagesSrc, /streaming=\{isStreaming\}/);
  assert.match(quickMessagesSrc, /isMessageStreaming\(streamingMessage, msg\.id\)/);
});

test('WHTEST-1225 / 1226: 首个输出之前被停止的流式消息也要并入列表，两处宿主同一口径', () => {
  const stoppedEmpty = { id: 'a1', role: 'assistant', content: '', status: 'stopped', tag: '已停止' };

  // 没有输出就不是「已在输出」：打字气泡与流式光标仍按 hasStreamOutput 判定。
  assert.equal(hasStreamOutput(null), false);
  assert.equal(hasStreamOutput(stoppedEmpty), false);
  assert.equal(hasStreamOutput({ id: 'a1', content: '写到一半' }), true);
  assert.equal(hasStreamOutput({ id: 'a1', content: '', thinking: '想一想' }), true);
  assert.equal(hasStreamOutput({ id: 'a1', content: '', toolCalls: [{ tool: 'x' }] }), true);

  // 但已停止的空流式消息必须并入：否则列表里只剩用户提问，「对话已暂停」没有处可挂。
  assert.equal(shouldMergeStreamingMessage(null), false);
  assert.equal(shouldMergeStreamingMessage({ id: 'a1', content: '' }), false, '还没停止的空消息是打字气泡，不并入');
  assert.equal(shouldMergeStreamingMessage({ id: 'a1', content: '', tag: '已停止' }), false, '只认 status，不猜标签');
  assert.equal(shouldMergeStreamingMessage(stoppedEmpty), true);
  assert.equal(shouldMergeStreamingMessage({ id: 'a1', content: '写到一半', status: 'stopped' }), true);
  const rows = mergeStreamingMessage([{ id: 'u1', content: '问' }, { id: 'u1b' }], shouldMergeStreamingMessage(stoppedEmpty) ? stoppedEmpty : null);
  assert.deepEqual(rows.map((row) => row.id), ['u1', 'u1b', 'a1']);

  // 两处消息区都经同一个判定并入流式消息（不是各写一份条件）。
  const chatMessages = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.messages.tsx'), 'utf8');
  const quickWidget = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.match(chatMessages, /mergeStreamingMessage\(\s*visiblePendingUser \? \[\.\.\.messages, visiblePendingUser\] : messages,\s*shouldMergeStreamingMessage\(streamingMessage\) \? streamingMessage : null,/);
  assert.match(quickWidget, /mergeStreamingMessage\(\s*visiblePendingUser \? \[\.\.\.rawMessages, visiblePendingUser\] : rawMessages,\s*shouldMergeStreamingMessage\(streamingMessage\) \? streamingMessage : null,/);
});

test('WHTEST-787: both chat hosts render the pending completedSession in the commit that clears streamingMessage', () => {
  const chatPageSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf-8');
  const quickWidgetSrc = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf-8');

  // 两处宿主的渲染数据源都经 resolveSessionDetail：与应用 completedSession 的 effect 共用同一个 ref 与 completedSeq，
  // 「尚未消费」的完成态在 streamingMessage 置空的同一次提交里就参与渲染，不再等被动 effect。
  for (const src of [chatPageSrc, quickWidgetSrc]) {
    assert.match(src, /resolveSessionDetail\(\{/);
    assert.match(src, /applied: appliedCompletedSeqRef\.current,/);
    assert.match(src, /completedSeq: stream\.completedSeq,/);
    assert.match(src, /completedSession: stream\.completedSession,/);
  }
  assert.match(chatPageSrc, /appliedCompletedSeqRef\.current = \{ id: activeId, seq: stream\.completedSeq \};\s*detailState\.setDetail\(stream\.completedSession\)/);
  assert.match(quickWidgetSrc, /appliedCompletedSeqRef\.current = \{ id: activeSessionId, seq: stream\.completedSeq \};\s*setDetail\(stream\.completedSession\)/);

  // 不再把消息源写死为「归属当前会话的 detail」（旧推导在完成的那次提交回退到审批暂停时的旧副本）。
  assert.doesNotMatch(chatPageSrc, /const activeDetail = detailState\.detail &&/);
  assert.doesNotMatch(quickWidgetSrc, /detail && detail\.id === activeSessionId\s*\?\s*detail\.messages/);
});

test('WHTEST-2645: 停止后的流式消息不再按流式渲染，两处宿主共用同一个判定', () => {
  // 用户点停止后本地立即置 status=stopped：等服务端落盘对齐期间，扫光实时计时 / 工具行进行中
  // 不得与「对话已暂停」同屏。抽屉此前漏了这个条件（完整对话页有），慢库环境下计时一直走。
  const live = { id: 'a1', content: '写到一半' };
  const stopped = { id: 'a1', content: '写到一半', status: 'stopped', tag: '已停止' };
  assert.equal(isMessageStreaming(live, 'a1'), true);
  assert.equal(isMessageStreaming(stopped, 'a1'), false, '已停止的消息立即退场，不等服务端对齐');
  assert.equal(isMessageStreaming({ id: 'a1', tag: '已停止' }, 'a1'), true, '只认 status，不猜标签');
  assert.equal(isMessageStreaming(live, 'other'), false);
  assert.equal(isMessageStreaming(null, 'a1'), false);
  assert.equal(isMessageStreaming(undefined, 'a1'), false);

  // 两处消息区都经同一个判定（不是各写一份条件——抽屉漏 stopped 判定的教训）。
  const chatMessages = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.messages.tsx'), 'utf8');
  const quickMessages = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.messages.tsx'), 'utf8');
  assert.match(chatMessages, /isMessageStreaming\(streamingMessage, message\.id\)/);
  assert.match(quickMessages, /isMessageStreaming\(streamingMessage, msg\.id\)/);
  assert.doesNotMatch(quickMessages, /msg\.id === streamingMessage\.id/);
});
