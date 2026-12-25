import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  buildLiveTurnIndex,
  computeTurnPopoverPosition,
  deriveTurnsFromMessages,
  resolveActiveTurnId,
  stripTurnExcerpt,
} from '../src/pages/chat/chatTurnRailUtils.ts';
import { mergeUpdatedTailDetail } from '../src/pages/chat/chatMessagePagination.ts';
import type { ChatMessage, ChatSessionDetail, ChatTurnIndexItem } from '../src/pages/chat/ChatPage.types.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function readText(relPath: string): string {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

function makeMsg(id: string, role: 'user' | 'assistant', content: string, extra?: Partial<ChatMessage>): ChatMessage {
  return {
    id,
    role,
    content,
    time: '08:45',
    ...extra,
  };
}

test('stripTurnExcerpt cleans markdown syntax while preserving #N issue numbers and truncates cleanly', () => {
  const cleaned = stripTurnExcerpt('### 标题\n> 引用 **加粗** 与 [链接](https://example.com) `code`', 40);
  assert.equal(cleaned, '标题 引用 加粗 与 链接 code');
  assert.equal(stripTurnExcerpt('#3 把消息流向上滚动分页加上', 40), '#3 把消息流向上滚动分页加上');
  assert.equal(stripTurnExcerpt('a'.repeat(30), 10), `${'a'.repeat(9)}…`);
});

test('deriveTurnsFromMessages groups user+assistant pairs and keeps proactive pushes distinct', () => {
  const msgs: ChatMessage[] = [
    makeMsg('m1', 'user', '旧分支合并进去了吗', { time: '01:30' }),
    makeMsg('m2', 'assistant', '**已全部合并进 main**，没有遗漏内容。', { time: '01:31' }),
    makeMsg('m3', 'assistant', '巡检正常，昨日构建 100% 通过。', {
      proactive: true,
      wakeupName: '工作日早报巡检',
      time: '09:00',
    }),
    makeMsg('m4', 'user', '', {
      images: [{ id: 'img-1', mediaType: 'image/png', bytes: 1234 }],
      time: '09:05',
    }),
    makeMsg('m5', 'assistant', '已识别截图内容。', { time: '09:05' }),
  ];

  const turns = deriveTurnsFromMessages(msgs);
  assert.equal(turns.length, 3);
  assert.deepEqual(
    turns.map((t) => ({ id: t.id, replyId: t.replyId, index: t.index, kind: t.kind })),
    [
      { id: 'm1', replyId: 'm2', index: 1, kind: 'turn' },
      { id: 'm3', replyId: 'm3', index: 2, kind: 'proactive' },
      { id: 'm4', replyId: 'm5', index: 3, kind: 'turn' },
    ],
  );
  assert.equal(turns[0].title, '旧分支合并进去了吗');
  assert.equal(turns[0].preview, '已全部合并进 main，没有遗漏内容。');
  assert.equal(turns[0].time, '01:31');
  assert.equal(turns[1].title, '工作日早报巡检');
  assert.equal(turns[2].imageCount, 1);
});

test('buildLiveTurnIndex overlays pending user and streaming reply atop server turnIndex', () => {
  const serverIndex: ChatTurnIndexItem[] = [
    { id: 'm1', replyId: 'm2', index: 1, kind: 'turn', title: '第一轮', preview: '回复一', time: '01:00' },
    { id: 'm3', replyId: 'm4', index: 2, kind: 'turn', title: '第二轮', preview: '回复二', time: '01:10' },
  ];
  const detail: ChatSessionDetail = {
    id: 'sess-main',
    title: '主会话',
    kind: 'main',
    messages: [makeMsg('m3', 'user', '第二轮'), makeMsg('m4', 'assistant', '回复二')],
    hasMore: true,
    totalMessages: 4,
    turnIndex: serverIndex,
    totalTurns: 2,
  };

  const pendingUser = makeMsg('tmp-u', 'user', '正在问第三轮', { time: '01:20' });
  const streaming = makeMsg('tmp-a', 'assistant', '正在流式生成第三轮回答…', { time: '01:20' });

  const live = buildLiveTurnIndex(detail, pendingUser, streaming);
  assert.equal(live.totalTurns, 3);
  assert.equal(live.items.length, 3);
  assert.equal(live.items[2].id, 'tmp-u');
  assert.equal(live.items[2].index, 3);
  assert.equal(live.items[2].preview, '正在流式生成第三轮回答…');
});

test('resolveActiveTurnId picks latest turn at bottom and accurate turn at focus line', () => {
  const turns = [{ id: 't1' }, { id: 't2' }, { id: 't3' }];
  assert.equal(resolveActiveTurnId(turns, [], 0, 800, true), 't3');

  // Jumped to t2 (scrolled to start with 20px scroll-margin-top): t2 sits at top=20, t3 at top=115 -> must pick t2
  const entries = [
    { id: 't1', top: -180, bottom: -10 },
    { id: 't2', top: 20, bottom: 100 },
    { id: 't3', top: 115, bottom: 260 },
  ];
  assert.equal(resolveActiveTurnId(turns, entries, 0, 800, false), 't2');
});

test('computeTurnPopoverPosition places hovercard right of dot and clamps cleanly within viewport', () => {
  const mid = computeTurnPopoverPosition({ top: 380, right: 274, bottom: 394, left: 252 }, 328, 130, 1440, 900);
  assert.equal(mid.left, 286);
  assert.equal(mid.top, 322);

  // Near bottom dot (like screenshot 27 of 28): clamps to 16px bottom safe margin
  const bottom = computeTurnPopoverPosition({ top: 860, right: 274, bottom: 874, left: 252 }, 328, 130, 1440, 900);
  assert.equal(bottom.top, 900 - 130 - 16);

  // Near top dot: clamps to 16px top safe margin
  const top = computeTurnPopoverPosition({ top: 10, right: 274, bottom: 24, left: 252 }, 328, 130, 1440, 900);
  assert.equal(top.top, 16);
});

test('mergeUpdatedTailDetail preserves turnIndex and totalTurns across paginated reloads', () => {
  const prev: ChatSessionDetail = {
    id: 'sess-main',
    title: '主会话',
    messages: [makeMsg('m1', 'user', '一'), makeMsg('m2', 'assistant', '答一'), makeMsg('m3', 'user', '二')],
    hasMore: false,
    totalMessages: 3,
    turnIndex: [
      { id: 'm1', replyId: 'm2', index: 1, kind: 'turn', title: '一', preview: '答一', time: '01:00' },
    ],
    totalTurns: 1,
  };
  const incoming: ChatSessionDetail = {
    id: 'sess-main',
    title: '主会话',
    messages: [makeMsg('m3', 'user', '二'), makeMsg('m4', 'assistant', '答二')],
    hasMore: true,
    totalMessages: 4,
    turnIndex: [
      { id: 'm1', replyId: 'm2', index: 1, kind: 'turn', title: '一', preview: '答一', time: '01:00' },
      { id: 'm3', replyId: 'm4', index: 2, kind: 'turn', title: '二', preview: '答二', time: '01:02' },
    ],
    totalTurns: 2,
  };
  const merged = mergeUpdatedTailDetail(prev, incoming);
  assert.equal(merged.messages.length, 4);
  assert.equal(merged.totalTurns, 2);
  assert.equal(merged.turnIndex?.length, 2);
});

test('ChatTurnRail follows modern-web-guidance for scrollspy, hovercard, and cross-page jump wiring', () => {
  const tsx = readText('pages/chat/ChatTurnRail.tsx');
  const css = readText('pages/chat/ChatTurnRail.css');
  const messagesTsx = readText('pages/chat/ChatPage.messages.tsx');
  const chatPageTsx = readText('pages/chat/ChatPage.tsx');

  // Scrollspy guidance: scroll-target-group + :is(:target-current, .is-current) + aria-current + focusable targets
  assert.match(css, /scroll-target-group:\s*auto;/);
  assert.match(css, /:is\(:target-current,\s*\.is-current\)/);
  assert.doesNotMatch(css, /:target-current\s*,\s*\.chat-turn-dot/);
  assert.match(tsx, /aria-current=\{isCurrent \? 'true' : undefined\}/);
  assert.match(messagesTsx, /id=\{`chat-msg-\$\{message\.id\}`\}/);
  assert.match(messagesTsx, /tabIndex=\{-1\}/);
  assert.match(messagesTsx, /role="region"/);

  // Hovercard / interest-triggered-tooltips guidance: popover="hint", role="tooltip", aria-describedby (no aria-expanded), Escape dismiss, hoverable card, allow-discrete
  assert.match(tsx, /popover:\s*'hint'/);
  assert.match(tsx, /role="tooltip"/);
  assert.match(tsx, /aria-describedby=\{isPreviewed \? hovercardId : undefined\}/);
  assert.doesNotMatch(tsx, /aria-expanded/);
  assert.match(tsx, /event\.key === 'Escape'/);
  assert.match(tsx, /onMouseEnter=\{clearTimers\}/);
  assert.match(css, /@starting-style/);
  assert.match(css, /transition-behavior:\s*allow-discrete;/);

  // Cross-page jump wiring
  assert.match(chatPageTsx, /onLoadUntilMessage=/);
  assert.match(messagesTsx, /<ChatTurnRail\b/);
});

test('buildLiveTurnIndex accepts the quick-chat drawer detail shape (no server turnIndex) unchanged', () => {
  // 抽屉 activeDetail 与完整页 detail 同构：没有服务端 turnIndex 快照时按已加载消息推导（同一回退），
  // 并把抽屉的 pendingUser / 流式回复实时并进来——不需要任何抽屉专用适配逻辑。
  const detail: ChatSessionDetail = {
    id: 'qc-sess',
    title: '专题会话',
    messages: [
      makeMsg('d1', 'user', '抽屉里问第一句', { time: '09:58' }),
      makeMsg('d2', 'assistant', '抽屉回复第一句', { time: '10:00' }),
      makeMsg('d3', 'user', '第二句', { time: '10:05' }),
    ],
    hasMore: false,
    totalMessages: 3,
  };
  const pendingUser = makeMsg('d4', 'user', '正在输入第三句', { time: '10:06' });

  const live = buildLiveTurnIndex(detail, pendingUser, null);
  assert.equal(live.items.length, 3);
  assert.deepEqual(
    live.items.map((t) => t.id),
    ['d1', 'd3', 'd4'],
  );
  assert.equal(live.totalTurns, 3);
  assert.equal(live.items[0].preview, '抽屉回复第一句');

  const streaming = makeMsg('d5', 'assistant', '正在流式生成抽屉回答…', { time: '10:06' });
  const live2 = buildLiveTurnIndex(detail, pendingUser, streaming);
  assert.equal(live2.items[2].id, 'd4');
  assert.equal(live2.items[2].replyId, 'd5');
  assert.equal(live2.items[2].preview, '正在流式生成抽屉回答…');
});

test('computeTurnPopoverPosition keeps the hovercard inside the viewport when the drawer hugs the screen right edge', () => {
  // 抽屉贴屏幕右缘、圆点位于视口右端：preferredLeft（圆点右侧 12px）越界时必须夹回视口内，
  // 卡片整体翻到圆点左侧且右缘保留 16px 安全边距（不出视口）。完整页圆点始终靠左，此夹紧只对抽屉生效。
  const clamped = computeTurnPopoverPosition(
    { top: 300, right: 990, bottom: 314, left: 968 },
    328,
    130,
    1000,
    900,
  );
  assert.equal(clamped.left, 1000 - 328 - 16);
  assert.ok(clamped.left + 328 <= 1000 - 16, 'hovercard right edge must stay inside the viewport');

  // 抽屉贴右缘但圆点还在中段（卡片放得下）：照常出现在圆点右侧，不触发夹紧。
  const normal = computeTurnPopoverPosition(
    { top: 300, right: 600, bottom: 314, left: 578 },
    328,
    130,
    1000,
    900,
  );
  assert.equal(normal.left, 612);
});
