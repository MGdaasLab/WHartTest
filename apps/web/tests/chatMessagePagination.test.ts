import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import {
  CHAT_MESSAGE_PAGE_SIZE,
  computePrependScrollTop,
  detectPrependedMessages,
  mergePrependedMessages,
  mergeUpdatedTailDetail,
} from '../src/pages/chat/chatMessagePagination.ts';
import type { ChatMessage, ChatSessionDetail } from '../src/pages/chat/ChatPage.types.ts';

function msg(id: string, content = id): ChatMessage {
  return { id, role: 'user', content };
}

function detail(
  id: string,
  messages: ChatMessage[],
  extra: Partial<ChatSessionDetail> = {},
): ChatSessionDetail {
  return {
    id,
    title: '主会话',
    messages,
    ...extra,
  };
}

test('mergePrependedMessages prepends unique older messages and preserves order', () => {
  const merged = mergePrependedMessages(
    [msg('m1'), msg('m2'), msg('m3')],
    [msg('m3'), msg('m4'), msg('m5')],
  );
  assert.deepEqual(
    merged.map((m) => m.id),
    ['m1', 'm2', 'm3', 'm4', 'm5'],
  );
});

test('mergeUpdatedTailDetail preserves already-loaded older prefix on tail reload', () => {
  const prev = detail('main-1', [msg('m21'), msg('m22'), msg('m23'), msg('m24')], {
    hasMore: true,
    oldestMessageId: 'm21',
    totalMessages: 24,
  });
  const incoming = detail('main-1', [msg('m23'), msg('m24'), msg('m25')], {
    hasMore: true,
    oldestMessageId: 'm23',
    totalMessages: 25,
  });

  const merged = mergeUpdatedTailDetail(prev, incoming);
  assert.deepEqual(
    merged.messages.map((m) => m.id),
    ['m21', 'm22', 'm23', 'm24', 'm25'],
  );
  assert.equal(merged.hasMore, true);
  assert.equal(merged.oldestMessageId, 'm21');
  assert.equal(merged.totalMessages, 25);
});

test('mergeUpdatedTailDetail keeps paginated viewport window when full stream session arrives', () => {
  const prev = detail('main-1', [msg('m56'), msg('m57')], {
    hasMore: true,
    oldestMessageId: 'm56',
    totalMessages: 57,
  });
  const fullIncoming = detail(
    'main-1',
    Array.from({ length: 59 }, (_, idx) => msg(`m${idx + 1}`)),
  );

  const merged = mergeUpdatedTailDetail(prev, fullIncoming);
  assert.deepEqual(
    merged.messages.map((m) => m.id),
    ['m56', 'm57', 'm58', 'm59'],
  );
  assert.equal(merged.hasMore, true);
  assert.equal(merged.oldestMessageId, 'm56');
  assert.equal(merged.totalMessages, 59);
});

test('mergeUpdatedTailDetail resets cleanly when switching sessions', () => {
  const prev = detail('s1', [msg('m1'), msg('m2')], { hasMore: true, totalMessages: 50 });
  const incoming = detail('s2', [msg('x1')], { hasMore: false, totalMessages: 1 });
  const merged = mergeUpdatedTailDetail(prev, incoming);
  assert.equal(merged.id, 's2');
  assert.deepEqual(
    merged.messages.map((m) => m.id),
    ['x1'],
  );
  assert.equal(merged.hasMore, false);
});

test('detectPrependedMessages and computePrependScrollTop lock viewport position on prepend', () => {
  assert.equal(detectPrependedMessages('m41', [msg('m1'), msg('m41'), msg('m42')]), true);
  assert.equal(detectPrependedMessages('m41', [msg('m41'), msg('m42'), msg('m43')]), false);
  assert.equal(detectPrependedMessages(null, [msg('m1')]), false);
  assert.equal(computePrependScrollTop(12, 1200, 3600), 2412);
  assert.equal(computePrependScrollTop(0, 1200, 1200), 0);
  assert.equal(CHAT_MESSAGE_PAGE_SIZE, 40);
});

test('chat page and quick chat wire scroll-up pagination and live memories_updated refresh', () => {
  const webSrc = path.resolve(import.meta.dirname, '..', 'src');
  const chatMessagesSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.messages.tsx'), 'utf8');
  const chatPageSrc = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  const quickWidgetSrc = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf8');
  const quickMessagesSrc = fs.readFileSync(
    path.join(webSrc, 'host/quickchat/QuickChatWidget.messages.tsx'),
    'utf8',
  );

  assert.match(chatMessagesSrc, /detectPrependedMessages/);
  assert.match(chatMessagesSrc, /computePrependScrollTop/);
  assert.match(chatMessagesSrc, /LOAD_OLDER_TOP_THRESHOLD_PX/);
  assert.match(chatPageSrc, /evt\.type === 'memories_updated'/);
  assert.match(quickWidgetSrc, /loadOlderMessages/);
  assert.match(quickWidgetSrc, /computePrependScrollTop/);
  assert.match(quickMessagesSrc, /qc-history-bar/);
});
