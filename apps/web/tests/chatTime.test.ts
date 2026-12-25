import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  clearSearchSessionGroupCollapse,
  createSessionGroupCollapseState,
  formatChatSessionTime,
  formatSessionGroupLabel,
  groupChatSessions,
  isSessionGroupCollapsedByDefault,
  isSessionGroupOpen,
  SESSION_GROUP_ORDER,
  setSessionGroupOpen,
  type ChatSessionTimeSource,
} from '../src/pages/chat/chatTime.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

const NOW_MS = new Date(2026, 11, 1, 16, 50, 0).getTime(); // 2026-12-01 16:50 local

test('groupChatSessions orders buckets from newest to oldest without duplicates', () => {
  // 夹具即真实出站契约（WHTEST-737/754）：服务端按查看者时区派生 group/updatedAt 文案，
  // 不下发 updatedAtIso/updatedAtTs；分档只能由文案映射，近 7 天等分组必须可达。
  const input: Array<ChatSessionTimeSource & { id: string }> = [
    { id: 'old-year', group: '一个月前', updatedAt: '2025-12-20 10:00' },
    { id: 'd15', group: '近 30 天', updatedAt: '11-16 16:50' },
    { id: 'today-1', group: '今天', updatedAt: '14:50' },
    { id: 'd5', group: '近 7 天', updatedAt: '11-26 16:50' },
    { id: 'yday', group: '昨天', updatedAt: '16:50' },
    { id: 'd31', group: '一个月前', updatedAt: '10-31 16:50' },
    { id: 'today-2', group: '今天', updatedAt: '12:50' },
    { id: 'd30', group: '近 30 天', updatedAt: '11-01 16:50' },
    { id: 'd7', group: '近 7 天', updatedAt: '11-24 16:50' },
    { id: 'd2', group: '近 7 天', updatedAt: '11-29 16:50' },
    { id: 'd8', group: '近 30 天', updatedAt: '11-23 16:50' },
  ];

  const zhGroups = groupChatSessions(input, 'zh', NOW_MS);
  assert.deepEqual(
    zhGroups.map((g) => g.key),
    [...SESSION_GROUP_ORDER],
  );
  assert.deepEqual(
    zhGroups.map((g) => g.label),
    ['今天', '昨天', '近 7 天', '近 30 天', '一个月前'],
  );
  assert.deepEqual(
    zhGroups.map((g) => g.defaultCollapsed),
    [false, false, false, false, true],
  );
  assert.deepEqual(
    zhGroups.map((g) => g.items.map((item) => item.id)),
    [
      ['today-1', 'today-2'],
      ['yday'],
      ['d5', 'd7', 'd2'],
      ['d15', 'd30', 'd8'],
      ['old-year', 'd31'],
    ],
  );

  const enGroups = groupChatSessions(input, 'en', NOW_MS);
  assert.deepEqual(
    enGroups.map((g) => g.label),
    ['Today', 'Yesterday', 'Last 7 days', 'Last 30 days', 'Over a month ago'],
  );
});

test('formatChatSessionTime maps backend groups and legacy earlier labels accurately', () => {
  assert.equal(formatChatSessionTime({ group: '今天', updatedAt: '刚刚' }, 'en', NOW_MS).groupKey, 'today');
  assert.equal(formatChatSessionTime({ group: '今天', updatedAt: '刚刚' }, 'en', NOW_MS).label, 'Just now');
  assert.equal(formatChatSessionTime({ group: '昨天', updatedAt: '23:30' }, 'zh', NOW_MS).groupKey, 'yesterday');
  assert.equal(formatChatSessionTime({ group: '近 7 天', updatedAt: '11-27 10:00' }, 'zh', NOW_MS).groupKey, 'last7days');
  assert.equal(formatChatSessionTime({ group: '上周', updatedAt: '11-25 10:00' }, 'zh', NOW_MS).groupKey, 'last7days');
  assert.equal(formatChatSessionTime({ group: '近 30 天', updatedAt: '11-12 09:00' }, 'zh', NOW_MS).groupKey, 'last30days');
  assert.equal(formatChatSessionTime({ group: '一个月前', updatedAt: '10-15 08:00' }, 'zh', NOW_MS).groupKey, 'overMonth');

  // 旧版「更早」若带日期或天数，还原精确分档；无日期时归入「一个月前」默认收起。
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '11-28 19:15' }, 'zh', NOW_MS).groupKey, 'last7days');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '11-15 19:15' }, 'zh', NOW_MS).groupKey, 'last30days');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '10-20 19:15' }, 'zh', NOW_MS).groupKey, 'overMonth');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '2025-12-30 18:00' }, 'zh', NOW_MS).groupKey, 'overMonth');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '3 天前' }, 'en', NOW_MS).groupKey, 'last7days');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '3 天前' }, 'en', NOW_MS).label, '3d ago');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '45 天前' }, 'zh', NOW_MS).groupKey, 'overMonth');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '23:31' }, 'zh', NOW_MS).groupKey, 'overMonth');
  assert.equal(formatChatSessionTime({ group: '更早', updatedAt: '' }, 'zh', NOW_MS).groupKey, 'overMonth');
});

test('collapse state defaults overMonth to collapsed and auto-expands during search', () => {
  assert.equal(isSessionGroupCollapsedByDefault('today'), false);
  assert.equal(isSessionGroupCollapsedByDefault('yesterday'), false);
  assert.equal(isSessionGroupCollapsedByDefault('last7days'), false);
  assert.equal(isSessionGroupCollapsedByDefault('last30days'), false);
  assert.equal(isSessionGroupCollapsedByDefault('overMonth'), true);

  let state = createSessionGroupCollapseState();
  assert.equal(isSessionGroupOpen('today', state, false), true);
  assert.equal(isSessionGroupOpen('yesterday', state, false), true);
  assert.equal(isSessionGroupOpen('last7days', state, false), true);
  assert.equal(isSessionGroupOpen('last30days', state, false), true);
  assert.equal(isSessionGroupOpen('overMonth', state, false), false);

  // 搜索态自动展开「一个月前」，且不污染非搜索态默认收起。
  assert.equal(isSessionGroupOpen('overMonth', state, true), true);
  state = setSessionGroupOpen(state, 'overMonth', false, true);
  assert.equal(isSessionGroupOpen('overMonth', state, true), false);
  state = clearSearchSessionGroupCollapse(state);
  assert.equal(isSessionGroupOpen('overMonth', state, true), true);
  assert.equal(isSessionGroupOpen('overMonth', state, false), false);

  // 用户手动展开「一个月前」与收起「今天」在非搜索态持久化。
  state = setSessionGroupOpen(state, 'overMonth', true, false);
  state = setSessionGroupOpen(state, 'today', false, false);
  assert.equal(isSessionGroupOpen('overMonth', state, false), true);
  assert.equal(isSessionGroupOpen('today', state, false), false);
  // 搜索态仍自动展开用户先前收起的「今天」。
  assert.equal(isSessionGroupOpen('today', state, true), true);
  assert.equal(formatSessionGroupLabel('overMonth', 'zh'), '一个月前');
  assert.equal(formatSessionGroupLabel('overMonth', 'en'), 'Over a month ago');
});

test('both QuickChat and ChatPage sidebars use native details/summary for collapsible groups', () => {
  for (const relPath of [
    'host/quickchat/QuickChatWidget.sidebar.tsx',
    'pages/chat/ChatPage.sessions.tsx',
  ]) {
    const src = fs.readFileSync(path.join(webSrc, relPath), 'utf8');
    assert.match(src, /<details[\s\S]*?open=\{isOpen\}/, `${relPath} should use native details driven by group open state`);
    assert.match(src, /onToggle=\{\(event\) =>\s*\{/, `${relPath} should sync collapse state on toggle`);
    assert.match(src, /<summary[\s\S]*?onClick=\{\(event\) =>\s*\{\s*event\.preventDefault\(\);/, `${relPath} should route clicks through the collapse store`);
    assert.match(src, /isSessionGroupOpen\(/, `${relPath} should resolve group open state`);
    assert.match(src, /setSessionGroupOpen\(prev, (?:groupKey|group\.key), !isOpen, isSearching, group\.defaultCollapsed\)/, `${relPath} should persist manual collapse`);
  }
});
