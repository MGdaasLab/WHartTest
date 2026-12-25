/**
 * t-990：host.openChatSession（徽标点击唤起抽屉聚焦拆解会话）的宿主侧钉住——
 * handoffId→sessionId 映射（有界 ≤20 / TTL 24h / 登出清理）、聚焦事件派发认领、
 * PluginIframe 三分支（命中抽屉聚焦 / 不可用回退 navigate / 查不到报错）、
 * 两条消费路径的映射写入（抽屉认领 + ChatPage 回退）、?session= 深链选中、
 * SDK / 服务端 allowlist 口径双侧 exact-match。
 *
 * 行为用例装假 window（Map 背书 localStorage；Node 自带 CustomEvent / EventTarget，
 * 派发与 preventDefault 都是同步真实现）；React / SDK 接线用源码断言（仓库惯例）。
 * 映射叶子模块相对导入 accountScope：与 quickChatDrawerWidth.test.ts 同一 registerHooks 做法。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('.') && !/\.[cm]?[jt]s$/.test(specifier)) {
      return nextResolve(specifier + '.ts', context);
    }
    return nextResolve(specifier, context);
  },
});

const {
  PLUGIN_CHAT_HANDOFF_SESSIONS_KEY,
  PLUGIN_CHAT_HANDOFF_SESSIONS_MAX,
  PLUGIN_CHAT_HANDOFF_SESSION_TTL_MS,
  QUICK_CHAT_FOCUS_SESSION_EVENT,
  recordPluginChatHandoffSession,
  resolvePluginChatHandoffSession,
  clearPluginChatHandoffSessions,
  dispatchQuickChatFocusSessionEvent,
} = await import('../src/host/pluginChatHandoffSessions.ts');
const { clearAccountScopedState } = await import('../src/host/accountScope.ts');

const dir = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(dir, '../src');
const repoRoot = path.resolve(dir, '../../..');
const iframePath = path.join(webSrc, 'host/PluginIframe.tsx');
const widgetPath = path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx');
const chatPagePath = path.join(webSrc, 'pages/chat/ChatPage.tsx');
const sdkPath = path.resolve(repoRoot, 'packages/ui-plugin-sdk/src/iframe-bridge.ts');
const serverPath = path.resolve(repoRoot, 'apps/server/src/wharttest_server/plugin_bridge_routes.py');

interface FakeStorage {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
}

function makeStorage(): FakeStorage {
  const map = new Map<string, string>();
  return {
    getItem: (key) => (map.has(key) ? (map.get(key) ?? null) : null),
    setItem: (key, value) => {
      map.set(key, value);
    },
    removeItem: (key) => {
      map.delete(key);
    },
  };
}

function installWindow(storage: FakeStorage): void {
  Object.defineProperty(globalThis, 'window', {
    value: { localStorage: storage },
    configurable: true,
    writable: true,
  });
}

function removeWindow(): void {
  Reflect.deleteProperty(globalThis, 'window');
}

function storedKeys(storage: FakeStorage): string[] {
  const raw = storage.getItem(PLUGIN_CHAT_HANDOFF_SESSIONS_KEY);
  if (!raw) return [];
  return Object.keys(JSON.parse(raw) as Record<string, unknown>);
}

test('event name matches the documented channel', () => {
  assert.equal(QUICK_CHAT_FOCUS_SESSION_EVENT, 'wharttest:quickchat-focus-session');
});

test('record/resolve roundtrip; blank ids are null-safe no-ops', () => {
  const storage = makeStorage();
  installWindow(storage);
  clearPluginChatHandoffSessions();
  try {
    recordPluginChatHandoffSession('handoff-a', 'sess-1');
    assert.equal(resolvePluginChatHandoffSession('handoff-a'), 'sess-1');
    assert.equal(resolvePluginChatHandoffSession('missing'), null);
    recordPluginChatHandoffSession('', 'sess-x');
    recordPluginChatHandoffSession('handoff-b', '  ');
    assert.equal(resolvePluginChatHandoffSession('handoff-b'), null);
    assert.deepEqual(storedKeys(storage), ['handoff-a']);
  } finally {
    removeWindow();
    clearPluginChatHandoffSessions();
  }
});

test('TTL: entries older than 24h resolve to null (lazy prune), fresh ones survive', () => {
  const storage = makeStorage();
  installWindow(storage);
  clearPluginChatHandoffSessions();
  try {
    const now = Date.now();
    recordPluginChatHandoffSession('h-expired', 'sess-old', now - PLUGIN_CHAT_HANDOFF_SESSION_TTL_MS - 1000);
    recordPluginChatHandoffSession('h-edge', 'sess-edge', now - PLUGIN_CHAT_HANDOFF_SESSION_TTL_MS + 1000);
    recordPluginChatHandoffSession('h-fresh', 'sess-new', now);
    assert.equal(resolvePluginChatHandoffSession('h-expired'), null, 'expired mapping must be dropped');
    assert.equal(resolvePluginChatHandoffSession('h-edge'), 'sess-edge', 'inside TTL still resolves');
    assert.equal(resolvePluginChatHandoffSession('h-fresh'), 'sess-new');
  } finally {
    removeWindow();
    clearPluginChatHandoffSessions();
  }
});

test('bounded registry: older entries are evicted beyond the 20-entry cap', () => {
  const storage = makeStorage();
  installWindow(storage);
  clearPluginChatHandoffSessions();
  try {
    assert.equal(PLUGIN_CHAT_HANDOFF_SESSIONS_MAX, 20);
    const base = Date.now();
    for (let i = 0; i < 25; i += 1) {
      recordPluginChatHandoffSession(`h-${i}`, `sess-${i}`, base + i);
    }
    const keys = storedKeys(storage);
    assert.equal(keys.length, 20, 'registry must stay bounded');
    assert.equal(resolvePluginChatHandoffSession('h-0'), null, 'oldest evicted');
    assert.equal(resolvePluginChatHandoffSession('h-4'), null, 'oldest evicted');
    assert.equal(resolvePluginChatHandoffSession('h-5'), 'sess-5');
    assert.equal(resolvePluginChatHandoffSession('h-24'), 'sess-24', 'newest survives');
  } finally {
    removeWindow();
    clearPluginChatHandoffSessions();
  }
});

test('logout / account switch clears the whole registry (accountScope registration)', () => {
  const storage = makeStorage();
  installWindow(storage);
  clearPluginChatHandoffSessions();
  try {
    recordPluginChatHandoffSession('h-1', 'sess-1');
    recordPluginChatHandoffSession('h-2', 'sess-2');
    assert.equal(resolvePluginChatHandoffSession('h-1'), 'sess-1');
    clearAccountScopedState();
    assert.equal(resolvePluginChatHandoffSession('h-1'), null);
    assert.equal(resolvePluginChatHandoffSession('h-2'), null);
    assert.deepEqual(storedKeys(storage), []);
  } finally {
    removeWindow();
    clearPluginChatHandoffSessions();
  }
});

test('focus event: cancelable, detail carries only sessionId, claim = preventDefault', () => {
  removeWindow();
  assert.equal(dispatchQuickChatFocusSessionEvent('sess-1'), false, 'no listener → fallback');
  const win = new EventTarget();
  Object.defineProperty(globalThis, 'window', {
    value: Object.assign(win, { localStorage: makeStorage() }),
    configurable: true,
    writable: true,
  });
  try {
    let seen = '';
    win.addEventListener(QUICK_CHAT_FOCUS_SESSION_EVENT, (event) => {
      const detail = (event as CustomEvent<{ sessionId?: unknown }>).detail;
      seen = typeof detail?.sessionId === 'string' ? detail.sessionId : '';
      assert.equal((event as Event).cancelable, true);
      (event as Event).preventDefault();
    });
    assert.equal(dispatchQuickChatFocusSessionEvent('sess-9'), true, 'claimed by the drawer');
    assert.equal(seen, 'sess-9');
  } finally {
    removeWindow();
    clearPluginChatHandoffSessions();
  }
});

test('source: openChatSession handler — three branches (focus / fallback / readable error)', () => {
  const src = fs.readFileSync(iframePath, 'utf8');
  const start = src.indexOf("if (method === 'host.openChatSession')");
  const end = src.indexOf("if (method === 'host.download')");
  assert.ok(start > 0 && end > start, 'handler must exist before host.download');
  const segment = src.slice(start, end);
  // 两种入参：handoffId（t-990 映射）或 sessionId 直传（MR4 智能体执行的「AI 对话」入口）；
  // 两者都没带才 reject，映射查不到仍可读报错。
  assert.match(segment, /if \(!handoffId && !directSessionId\) \{[\s\S]*?throw new Error\('handoffId or sessionId is required for host\.openChatSession'\)/);
  assert.match(segment, /resolvePluginChatHandoffSession\(handoffId\) \?\? ''/);
  assert.match(segment, /if \(!mappedSessionId\) \{[\s\S]*?throw new Error\([\s\S]*?no longer available/);
  assert.match(segment, /const claimedByQuickChat = dispatchQuickChatFocusSessionEvent\(mappedSessionId\);/);
  assert.match(segment, /if \(!claimedByQuickChat\) \{/);
  assert.match(segment, /navigate\(`\/app\/chat\?session=\$\{encodeURIComponent\(mappedSessionId\)\}`\)/);
  const dispatchAt = segment.indexOf('dispatchQuickChatFocusSessionEvent');
  const navigateAt = segment.indexOf('navigate(`/app/chat?session=');
  assert.ok(dispatchAt > 0 && navigateAt > dispatchAt, 'dispatch must precede the fallback navigate');
});

test('source: focus listener checks drawer availability before claiming, then focuses', () => {
  const src = fs.readFileSync(widgetPath, 'utf8');
  const start = src.indexOf('聚焦转交会话」（host.openChatSession，t-990）');
  const end = src.indexOf('}, [enabled, config, isChatPage, focusSession]);');
  assert.ok(start > 0 && end > start);
  const segment = src.slice(start, end);
  assert.match(segment, /if \(!sessionId \|\| !config \|\| isChatPage\) return;/);
  assert.match(segment, /event\.preventDefault\(\);\s*focusSession\(sessionId\);/);
  assert.match(segment, /window\.addEventListener\(QUICK_CHAT_FOCUS_SESSION_EVENT, onFocusSession\);/);
});

test('source: focused session goes through the session-row selectSession path', () => {
  const src = fs.readFileSync(widgetPath, 'utf8');
  assert.match(
    src,
    /ctrl\.consumeFocusSession\(\);\s*selectSessionRef\.current\(sessionId\);/,
    'focus must reuse the same activation path as clicking a session row',
  );
  assert.match(src, /if \(ctrl\.pendingFocusSession\) return;/, 'auto-locate must yield to an explicit focus');
});

test('source: mapping is written on both consumption paths', () => {
  const widget = fs.readFileSync(widgetPath, 'utf8');
  const chatPage = fs.readFileSync(chatPagePath, 'utf8');
  // ① 抽屉认领路径：claim 携带 handoff.id，发送建会话成功处补记映射。
  assert.match(widget, /delivery === 'drawer-send'\) openWithPrompt\(handoff\.prompt, handoff\.id, handoff\.nodeId, scope\)/);
  assert.match(widget, /claimedHandoffIdRef\.current = claimedHandoffId;/);
  assert.match(
    widget,
    /if \(claimedHandoffIdRef\.current\) \{\s*recordPluginChatHandoffSession\(claimedHandoffIdRef\.current, created\.id\);\s*\}/,
  );
  assert.match(
    widget,
    /\.finally\(\(\) => \{\s*claimedHandoffIdRef\.current = null;\s*claimedHandoffScopeRef\.current = null;\s*\}\);/,
  );
  // ② ChatPage 回退路径：chatHandoff 深链自动发送建会话成功处补记映射。
  assert.match(chatPage, /chatHandoffSessionRef\.current = handoff\.id;/);
  assert.match(
    chatPage,
    /if \(chatHandoffSessionRef\.current\) \{\s*recordPluginChatHandoffSession\(chatHandoffSessionRef\.current, created\.id\);\s*\}/,
  );
  assert.match(chatPage, /\.finally\(\(\) => \{\s*chatHandoffSessionRef\.current = null;\s*\}\);/);
});

test('source: ?session=<id> deep link selects the session silently', () => {
  const chatPage = fs.readFileSync(chatPagePath, 'utf8');
  assert.match(chatPage, /const requestedSessionId = readQueryParam\(locationPath, 'session'\)\.trim\(\);/);
  assert.match(
    chatPage,
    /if \(!requestedSessionId \|\| appliedRequestedSessionRef\.current === requestedSessionId\) return;\s*appliedRequestedSessionRef\.current = requestedSessionId;\s*setSessionSwitchSeq\(\(prev\) => prev \+ 1\);\s*applyActiveId\(requestedSessionId\);/,
    'deep link must select the requested session (404 falls back silently via the notFoundId path)',
  );
});

test('source: allowlist is exact-match on both SDK and server sides', () => {
  const sdk = fs.readFileSync(sdkPath, 'utf8');
  assert.match(
    sdk,
    /method === 'host\.openChat' \|\| method === 'host\.openChatSession'\) \{[\s\S]{0,400}?return false;/,
  );
  const server = fs.readFileSync(serverPath, 'utf8');
  assert.match(
    server,
    /bridge_method in \("host\.openChat", "host\.openChatSession"\):[\s\S]{0,400}?return False/,
  );
});
