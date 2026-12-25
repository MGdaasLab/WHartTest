import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { formatUnreadBadge, parseLiveEventLine } from '../src/pages/chat/chatLiveEvents.ts';

test('formatUnreadBadge formats zero, normal counts, and 99+ cap cleanly', () => {
  assert.equal(formatUnreadBadge(0), '');
  assert.equal(formatUnreadBadge(-3), '');
  assert.equal(formatUnreadBadge(Number.NaN), '');
  assert.equal(formatUnreadBadge(1), '1');
  assert.equal(formatUnreadBadge(42), '42');
  assert.equal(formatUnreadBadge(99), '99');
  assert.equal(formatUnreadBadge(100), '99+');
  assert.equal(formatUnreadBadge(512), '99+');
});

test('parseLiveEventLine parses SSE data frames and ignores heartbeats or malformed lines', () => {
  assert.equal(parseLiveEventLine(': keepalive'), null);
  assert.equal(parseLiveEventLine(''), null);
  assert.equal(parseLiveEventLine('data: '), null);
  assert.equal(parseLiveEventLine('data: {not-json'), null);
  assert.equal(parseLiveEventLine('data: {"noType": 1}'), null);

  const evt = parseLiveEventLine(
    'data: {"type":"proactive_message","sessionId":"main-u1","unreadCount":3,"wakeupName":"晨报"}',
  );
  assert.deepEqual(evt, {
    type: 'proactive_message',
    sessionId: 'main-u1',
    unreadCount: 3,
    wakeupName: '晨报',
  });
});

test('full chat and quick chat wire live SSE store, unread clearing, and account reset', () => {
  const eventStreamSrc = readFileSync(
    new URL('../src/pages/chat/chatEventStream.ts', import.meta.url),
    'utf8',
  );
  const chatPageSrc = readFileSync(
    new URL('../src/pages/chat/ChatPage.tsx', import.meta.url),
    'utf8',
  );
  const quickChatSrc = readFileSync(
    new URL('../src/host/quickchat/QuickChatWidget.tsx', import.meta.url),
    'utf8',
  );

  assert.match(eventStreamSrc, /onAccountCleared\(\(\) => \{\s*chatLiveStore\.reset\(\);/);
  assert.match(chatPageSrc, /useChatLiveEvents\(true,\s*handleLiveEvent\)/);
  assert.match(chatPageSrc, /markMainSessionRead\(\)/);
  assert.match(quickChatSrc, /useMainSessionUnread\(/);
  assert.match(quickChatSrc, /useChatLiveEvents\(ctrl\.visible,\s*handleQuickChatLiveEvent\)/);
  assert.match(quickChatSrc, /qc-unread-badge/);
});

test('quick chat reading a non-main session keeps the main unread and reports that session read (WHTEST-957)', () => {
  const quickChatSrc = readFileSync(
    new URL('../src/host/quickchat/QuickChatWidget.tsx', import.meta.url),
    'utf8',
  );
  const start = quickChatSrc.indexOf('const handleQuickChatLiveEvent = useCallback(');
  const end = quickChatSrc.indexOf('useChatLiveEvents(ctrl.visible, handleQuickChatLiveEvent)');
  assert.ok(start !== -1 && end !== -1 && end > start, 'quick chat live handler must exist');
  const handler = quickChatSrc.slice(start, end);

  // 正打开的会话收到推送：主会话才走 markQuickChatMainRead（全局角标 + main-session/read）。
  assert.match(
    handler,
    /if \(evt\.sessionId && evt\.sessionId === activeSessionIdRef\.current\) \{\s*if \(activeIsMainSessionRef\.current\) \{\s*markQuickChatMainRead\(\);\s*\} else \{/,
  );
  // 其它会话（系统执行等）：只清该会话未读并走通用已读接口。
  assert.match(
    handler,
    /\} else \{[^}]*?chatLiveStore\.setSessionUnread\(evt\.sessionId, 0\);\s*chatApi\.markSessionRead\(evt\.sessionId\)/,
  );
  assert.equal(
    handler.match(/markQuickChatMainRead\(\)/g)?.length,
    1,
    'main-session read must only be reachable from the main-session branch',
  );
  // 分流依据与 ChatPage 同口径：当前打开的会话是否主会话。
  assert.match(
    quickChatSrc,
    /activeIsMainSessionRef\.current = isMainSession\(/,
  );
  assert.match(handler, /\[ctrl\.panelOpen, ctrl\.visible, refreshSessions, markQuickChatMainRead\]/);
});
