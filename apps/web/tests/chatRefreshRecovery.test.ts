import assert from 'node:assert/strict';
import test from 'node:test';
import {
  MAX_MARKER_AGE_MS,
  clearInflightTurn,
  isAutoStoppedReply,
  markInflightTurn,
  readInflightTurn,
  readRememberedSession,
  rememberActiveSession,
  resolveRefreshRecovery,
} from '../src/pages/chat/chatRefreshRecovery.ts';

/** 内存 sessionStorage mock：node 环境无 window，注入后验证存储路径。 */
function installStorage() {
  const map = new Map();
  const storage = {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => void map.set(k, String(v)),
    removeItem: (k) => void map.delete(k),
    clear: () => map.clear(),
    key: (i) => [...map.keys()][i] ?? null,
    get length() { return map.size; },
  };
  globalThis.window = { sessionStorage: storage };
  return storage;
}
function uninstallStorage() {
  delete globalThis.window;
}

test('resolveRefreshRecovery: stopped reply / dangling question recover, complete does not', () => {
  const marker = { userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1000 };
  const stopped = { id: 's1', messages: [{ id: 'm1', role: 'user' }, { id: 'm2', role: 'assistant', status: 'stopped' }] };
  assert.deepEqual(resolveRefreshRecovery(stopped, marker, 2000), { recover: true, reason: 'stopped-reply' });
  const dangling = { id: 's1', messages: [{ id: 'm1', role: 'user' }] };
  assert.deepEqual(resolveRefreshRecovery(dangling, marker, 2000), { recover: true, reason: 'dangling-question' });
  const complete = { id: 's1', messages: [{ id: 'm1', role: 'user' }, { id: 'm2', role: 'assistant', status: 'ok' }] };
  assert.deepEqual(resolveRefreshRecovery(complete, marker, 2000), { recover: false, reason: null });
});

test('WHTEST-994 刷新形态：正文停在半截 / 只有思考 / 一字未出的已停止回复都可续跑', () => {
  // 截图一：刷新后回复正文停在半截；截图二：只有思考过程、没有正文；再加上首个输出之前就被打断的空回复。
  // 三者在服务端都落成 status=stopped（后端 WHTEST-994 / 1226 回归），界面一律给出「对话已暂停」+「继续生成」。
  const marker = { userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1000 };
  const user = { id: 'm1', role: 'user' };
  for (const reply of [
    { id: 'm2', role: 'assistant', status: 'stopped', content: '写到一半' },
    { id: 'm2', role: 'assistant', status: 'stopped', content: '', thinking: 'The user is asking…' },
    { id: 'm2', role: 'assistant', status: 'stopped', content: '' },
    { id: 'm2', role: 'assistant', status: 'stopped', content: '', toolCalls: [{ tool: 'x' }] },
  ]) {
    assert.deepEqual(
      resolveRefreshRecovery({ id: 's1', messages: [user, reply] }, marker, 2000),
      { recover: true, reason: 'stopped-reply' },
      JSON.stringify(reply),
    );
  }
});

test('收尾：系统自动停止（带 stopReason）的回复不是被刷新打断，不提供「继续生成」', () => {
  const marker = { userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1000 };
  // 步数到顶 / 模型出错 / 超时，以及界面认不出的原因：都按系统自动停止处理，不做原提问重发。
  for (const stopReason of ['max_iters', 'error', 'timeout', 'some-future-reason']) {
    const auto = {
      id: 's1',
      messages: [
        { id: 'm1', role: 'user' },
        { id: 'm2', role: 'assistant', status: 'stopped', content: '写到一半', stopReason, stopDetail: '80' },
      ],
    };
    assert.deepEqual(
      resolveRefreshRecovery(auto, marker, 2000),
      { recover: false, reason: null },
      'stopReason=' + stopReason,
    );
    assert.equal(isAutoStoppedReply(auto.messages[1]), true);
  }
  // 没有 stopReason（用户停止 / 刷新断流）与空白原因都按可续跑处理。
  for (const stopReason of [undefined, '', '   ']) {
    const manual = {
      id: 's1',
      messages: [{ id: 'm1', role: 'user' }, { id: 'm2', role: 'assistant', status: 'stopped', stopReason }],
    };
    assert.deepEqual(resolveRefreshRecovery(manual, marker, 2000), { recover: true, reason: 'stopped-reply' });
    assert.equal(isAutoStoppedReply(manual.messages[1]), false);
  }
  // 非字符串的 stopReason（坏数据）不当成自动停止。
  assert.equal(isAutoStoppedReply({ id: 'a', role: 'assistant', stopReason: 1 as unknown as string }), false);
});

test('resolveRefreshRecovery: wrong session / no marker / stale marker do not recover', () => {
  const marker = { userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1000 };
  const detail = { id: 's2', messages: [{ id: 'm', role: 'assistant', status: 'stopped' }] };
  assert.equal(resolveRefreshRecovery(detail, marker, 2000).recover, false);
  assert.equal(resolveRefreshRecovery(detail, null, 2000).recover, false);
  const same = { id: 's1', messages: [{ id: 'm', role: 'assistant', status: 'stopped' }] };
  assert.equal(resolveRefreshRecovery(same, marker, 1000 + MAX_MARKER_AGE_MS + 1).recover, false);
});

test('remember / read active session is account-scoped', () => {
  installStorage();
  try {
    rememberActiveSession('u1', 's1');
    assert.equal(readRememberedSession('u1'), 's1');
    assert.equal(readRememberedSession('u2'), null);
    rememberActiveSession('u1', null);
    assert.equal(readRememberedSession('u1'), null);
  } finally { uninstallStorage(); }
});

test('in-flight marker set / read / clear lifecycle', () => {
  installStorage();
  try {
    markInflightTurn({ userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1000 });
    assert.equal(readInflightTurn('u1').sessionId, 's1');
    assert.equal(readInflightTurn('u2'), null);
    // 清其它会话不影响本会话
    clearInflightTurn('u1', 'sOther');
    assert.equal(readInflightTurn('u1').sessionId, 's1');
    clearInflightTurn('u1', 's1');
    assert.equal(readInflightTurn('u1'), null);
  } finally { uninstallStorage(); }
});

test('storage unavailable degrades silently (no window)', () => {
  uninstallStorage();
  rememberActiveSession('u1', 's1');
  assert.equal(readRememberedSession('u1'), null);
  markInflightTurn({ userId: 'u1', sessionId: 's1', content: 'q', startedAt: 1 });
  assert.equal(readInflightTurn('u1'), null);
  clearInflightTurn('u1', 's1');
});
