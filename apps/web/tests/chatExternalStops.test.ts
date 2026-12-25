/**
 * WHTEST-1240：同一会话并发多条插件外部 AI 流时，停止键要停掉全部，收尾只摘自己的回调。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { ChatExternalStopRegistry } from '../src/pages/chat/chatExternalStops.ts';

test('同一会话两条在途调用：先结束的一条不能摘掉后一条的停止回调', () => {
  const registry = new ChatExternalStopRegistry();
  const stopped: string[] = [];
  registry.register('s-1', 'call-a', () => stopped.push('a'));
  registry.register('s-1', 'call-b', () => stopped.push('b'));

  registry.release('s-1', 'call-a');
  assert.deepEqual(stopped, []);
  assert.equal(registry.has('s-1'), true);
  assert.equal(registry.stopSession('s-1'), true);
  assert.deepEqual(stopped, ['b']);
  assert.equal(registry.stopSession('s-1'), false);

  // 停掉之后再登记的调用互不影响。
  registry.register('s-1', 'call-c', () => stopped.push('c'));
  registry.release('s-1', 'call-a');
  assert.equal(registry.stopSession('s-1'), true);
  assert.deepEqual(stopped, ['b', 'c']);
});

test('同一会话点停止：所有在途调用一起停，单个回调抛错不挡住其它回调', () => {
  const registry = new ChatExternalStopRegistry();
  const stopped: string[] = [];
  registry.register('s-2', 'a', () => {
    throw new Error('plugin exploded');
  });
  registry.register('s-2', 'b', () => stopped.push('b'));
  registry.register('other', 'c', () => stopped.push('other'));

  assert.equal(registry.stopSession('s-2'), true);
  assert.deepEqual(stopped, ['b']);
  // 另一个会话不受影响。
  assert.equal(registry.stopSession('other'), true);
  assert.deepEqual(stopped, ['b', 'other']);
});

test('stopAll 跨会话清理；空 sessionId / callId 不登记', () => {
  const registry = new ChatExternalStopRegistry();
  const stopped: string[] = [];
  registry.register('', 'a', () => stopped.push('no-session'));
  registry.register('s-3', '', () => stopped.push('no-call'));
  registry.register('s-3', 'a', () => stopped.push('a'));
  registry.register('s-4', 'b', () => stopped.push('b'));

  registry.stopAll();
  assert.deepEqual(stopped.sort(), ['a', 'b']);
  assert.equal(registry.stopSession('s-3'), false);
});
