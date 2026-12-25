import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { clearAccountScopedState, onAccountCleared } from '../src/host/accountScope.ts';
import {
  clearRecentMemoryCache,
  clearRecentVisits,
  cycleSearchScope,
  parseSearchQuery,
  readRecentVisits,
  recentCacheGeneration,
  recordRecentVisit,
  splitHighlightSegments,
  type RecentStorageLike,
} from '../src/host/CommandPalette.model.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));

function createMemoryStorage(): RecentStorageLike {
  const map = new Map<string, string>();
  return {
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => {
      map.set(k, v);
    },
    removeItem: (k) => {
      map.delete(k);
    },
  };
}

test('parseSearchQuery handles command/project/page/session/ask prefixes and multi-token queries', () => {
  const cmd = parseSearchQuery('  > 切换 主题 ', 'all');
  assert.equal(cmd.effectiveScope, 'commands');
  assert.equal(cmd.prefix, '>');
  assert.equal(cmd.prefixLocked, true);
  assert.equal(cmd.isAskPrefix, false);
  assert.equal(cmd.searchText, '切换 主题');
  assert.deepEqual(cmd.tokens, ['切换', '主题']);

  const proj = parseSearchQuery('@alpha', 'pages');
  assert.equal(proj.effectiveScope, 'projects');
  assert.equal(proj.prefix, '@');
  assert.equal(proj.searchText, 'alpha');

  const page = parseSearchQuery('/skills', 'commands');
  assert.equal(page.effectiveScope, 'pages');
  assert.equal(page.prefix, '/');

  const sess = parseSearchQuery('#排查', 'all');
  assert.equal(sess.effectiveScope, 'sessions');
  assert.equal(sess.prefix, '#');

  const ask = parseSearchQuery('? 如何配置 MCP', 'projects');
  assert.equal(ask.isAskPrefix, true);
  assert.equal(ask.prefix, '?');
  assert.equal(ask.searchText, '如何配置 MCP');

  const plain = parseSearchQuery('deepseek', 'ai');
  assert.equal(plain.effectiveScope, 'ai');
  assert.equal(plain.prefix, null);
  assert.equal(plain.prefixLocked, false);
  assert.deepEqual(plain.tokens, ['deepseek']);
});

test('cycleSearchScope wraps around forward and backward', () => {
  assert.equal(cycleSearchScope('all', 1), 'pages');
  assert.equal(cycleSearchScope('commands', 1), 'all');
  assert.equal(cycleSearchScope('all', -1), 'commands');
  assert.equal(cycleSearchScope('pages', -1), 'all');
});

test('splitHighlightSegments merges overlapping tokens and handles regex metacharacters safely', () => {
  const merged = splitHighlightSegments('DeepSeek-V4.1-Flash', ['deep', 'seek', 'deepseek']);
  assert.deepEqual(merged, [
    { text: 'DeepSeek', match: true },
    { text: '-V4.1-Flash', match: false },
  ]);

  const special = splitHighlightSegments('C++ (v1.0) [beta]', ['c++', '(v1.0)']);
  assert.deepEqual(special, [
    { text: 'C++', match: true },
    { text: ' ', match: false },
    { text: '(v1.0)', match: true },
    { text: ' [beta]', match: false },
  ]);

  const empty = splitHighlightSegments('Dashboard', []);
  assert.deepEqual(empty, [{ text: 'Dashboard', match: false }]);
});

test('recent visits maintain LRU order, 6-item cap, per-account isolation, and accountScope cache reset', () => {
  const storage = createMemoryStorage();
  clearAccountScopedState();

  for (let i = 1; i <= 7; i += 1) {
    recordRecentVisit(
      'user-a',
      { id: `route:/p${i}`, kind: 'route', label: `Page ${i}`, icon: 'dashboard', path: `/p${i}` },
      storage,
      i * 1000,
    );
  }
  let listA = readRecentVisits('user-a', storage);
  assert.equal(listA.length, 6);
  assert.equal(listA[0].id, 'route:/p7');
  assert.equal(listA[5].id, 'route:/p2');

  // Re-visiting an existing entry moves it to front without duplicates
  recordRecentVisit(
    'user-a',
    { id: 'route:/p3', kind: 'route', label: 'Page 3', icon: 'dashboard', path: '/p3' },
    storage,
    9999,
  );
  listA = readRecentVisits('user-a', storage);
  assert.equal(listA[0].id, 'route:/p3');
  assert.equal(listA.length, 6);

  // Account isolation: user-b sees empty list
  assert.deepEqual(readRecentVisits('user-b', storage), []);

  // Account switch clears memory cache generation via accountScope hook
  const unsub = onAccountCleared(clearRecentMemoryCache);
  const beforeGen = recentCacheGeneration();
  clearAccountScopedState();
  assert.equal(recentCacheGeneration(), beforeGen + 1);
  unsub();

  // Verify CommandPalette.tsx registers clearRecentMemoryCache on accountScope
  const paletteSrc = fs.readFileSync(
    path.resolve(__dirname, '../src/host/CommandPalette.tsx'),
    'utf8',
  );
  assert.match(paletteSrc, /onAccountCleared\(clearRecentMemoryCache\)/);

  clearRecentVisits('user-a', storage);
  assert.deepEqual(readRecentVisits('user-a', storage), []);
});
