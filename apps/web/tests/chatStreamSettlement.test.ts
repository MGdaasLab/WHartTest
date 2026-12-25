/**
 * t-773：流式请求落定后必须分清「用户停止 / 页面卸载 / 传输中断 / 真正失败」。
 *
 * 现象：对话页里正在流式回复的会话有几率停止输出。真实浏览器（Chrome）实测：新建会话、来回切换
 * 都不会打断后台流；打断它的是整页重载（开发服务器对每次源码变更都做 page reload）。而页面卸载时
 * 浏览器以 AbortError 中断在途 fetch、signal 并未 aborted，旧逻辑把它当成用户停止并清掉在途标记，
 * 刷新后 WHTEST-994 的「继续生成」因此永远不出现。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  isAbortErrorName,
  isTransportInterruption,
  resolveStreamSettlement,
  type StreamSettlementInput,
} from '../src/pages/chat/chatStreamSettlement.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const chatSrc = path.resolve(__dirname, '../src/pages/chat');
const read = (name: string): string => fs.readFileSync(path.join(chatSrc, name), 'utf8');

const BASE: Omit<StreamSettlementInput, 'error'> = {
  completed: false,
  signalAborted: false,
  documentUnloading: false,
  receivedOutput: true,
};
const UNLOAD_ABORT = new DOMException('The user aborted a request.', 'AbortError');

test('t-773 根因：文档卸载（刷新 / 整页重载）打断的请求不是用户停止', () => {
  assert.equal(
    resolveStreamSettlement({ ...BASE, error: UNLOAD_ABORT, documentUnloading: true }),
    'unloading',
    '卸载期间的 AbortError（signal 未 aborted）不得按 stopped 收尾，否则在途标记被清、刷新后无法续跑',
  );
  assert.equal(
    resolveStreamSettlement({ ...BASE, error: new TypeError('Failed to fetch'), documentUnloading: true }),
    'unloading',
    '个别浏览器把卸载中断上抛成网络错误，同样按卸载处理',
  );
  assert.equal(
    resolveStreamSettlement({ ...BASE, error: null, documentUnloading: true }),
    'unloading',
  );
});

test('t-773：用户显式停止永远是 stopped，即便同时正在卸载', () => {
  assert.equal(
    resolveStreamSettlement({ ...BASE, signalAborted: true, documentUnloading: true, error: UNLOAD_ABORT }),
    'stopped',
  );
  assert.equal(resolveStreamSettlement({ ...BASE, signalAborted: true }), 'stopped');
});

test('t-773：页面还在时的传输中断按 interrupted 处理——已有输出不算失败', () => {
  assert.equal(resolveStreamSettlement({ ...BASE, error: UNLOAD_ABORT }), 'interrupted');
  assert.equal(
    resolveStreamSettlement({ ...BASE, error: new TypeError('Failed to fetch') }),
    'interrupted',
  );
  // 读尽但没有 done（代理断流 / 服务端提前收尾）
  assert.equal(resolveStreamSettlement({ ...BASE, error: null }), 'interrupted');
});

test('t-773：没有输出就断掉、或真正的 HTTP 错误，仍是失败', () => {
  assert.equal(
    resolveStreamSettlement({ ...BASE, receivedOutput: false, error: UNLOAD_ABORT }),
    'failed',
  );
  assert.equal(
    resolveStreamSettlement({ ...BASE, receivedOutput: false, error: null }),
    'failed',
  );
  const httpError = Object.assign(new Error('请求失败（500）'), { status: 500 });
  assert.equal(resolveStreamSettlement({ ...BASE, error: httpError }), 'failed');
});

test('t-773：done 到达即为 completed，优先于一切', () => {
  assert.equal(resolveStreamSettlement({ ...BASE, completed: true }), 'completed');
  assert.equal(
    resolveStreamSettlement({ ...BASE, completed: true, signalAborted: true, documentUnloading: true }),
    'completed',
  );
});

test('t-773：中止 / 网络错误的形态判定', () => {
  assert.equal(isAbortErrorName(UNLOAD_ABORT), true);
  assert.equal(isAbortErrorName(Object.assign(new Error('x'), { name: 'AbortError' })), true);
  assert.equal(isAbortErrorName(new Error('AbortError')), false, '按 name 而不是 message 判定');
  assert.equal(isAbortErrorName(null), false);
  assert.equal(isTransportInterruption(new TypeError('Failed to fetch')), true);
  assert.equal(isTransportInterruption(new Error('boom')), false);
});

test('t-773 接线：清在途标记只属于「完成 / 用户停止 / 失败」；新建会话不得 stop 旧流', () => {
  const store = read('ChatStreamStore.ts');
  const sendMessage = store.match(/async sendMessage\(\{[\s\S]*?\n  \}\n/);
  assert.ok(sendMessage, 'ChatStreamStore 必须保留 sendMessage');
  const body = sendMessage[0];
  assert.ok(body.includes('resolveStreamSettlement('), 'sendMessage 的收尾必须经 resolveStreamSettlement 判定');
  assert.ok(body.includes('documentUnloading'), '落定判定必须带入文档卸载状态');
  // done / stopped 终态在共用的 turnEventHandlers 里清（同一文件），sendMessage 自己只剩用户停止、
  // 失败与服务端回合异常终态（error 事件）三处；卸载与传输中断都不在这里清：传输中断先接回
  // 服务端仍在进行的回合（WHTEST-994）。
  assert.equal(
    body.split('clearInflightTurn(').length - 1,
    3,
    'sendMessage 只在用户停止 / 失败 / 服务端回合异常终态三处清在途标记；卸载与传输中断都要留给「继续生成」',
  );
  const interrupted = body.match(/settlement === 'interrupted'\) \{([\s\S]*?)\n    \}/)?.[1] ?? '';
  assert.ok(interrupted.includes('resumeTurn(targetId, { afterInterrupt: true })'), '传输中断先接回服务端仍在进行的回合');
  assert.ok(!interrupted.includes('clearInflightTurn('), '传输中断不直接清在途标记');
  assert.match(
    body,
    /settlement === 'stopped'\) \{[\s\S]{0,160}?clearInflightTurn\(this\.accountUserId, targetId\);/,
    '用户停止才清在途标记',
  );
  assert.match(
    body,
    /settlement === 'failed'\) \{[\s\S]{0,80}?clearInflightTurn\(this\.accountUserId, targetId\);/,
    '请求失败才清在途标记',
  );

  const chatPage = read('ChatPage.tsx');
  const createSession = chatPage.match(/const createSession = async \(\) => \{([\s\S]*?)\n\s*\};/);
  assert.ok(createSession, 'ChatPage 必须保留 createSession 函数');
  for (const forbidden of [
    'chatStreamStore.stop(',
    'chatStreamStore.clearSession(',
    'chatStreamStore.resetAll(',
  ]) {
    assert.ok(!createSession[1].includes(forbidden), '新建会话不得打断旧流：' + forbidden);
  }
});
