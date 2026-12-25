/**
 * WHTEST-1261 回归：流式增量的合并通知调度器（10 个会话并发时前端渲染风暴的治理点）。
 *
 * 大模型按 token 产流，SSE delta 每秒几十条；之前每条 delta 都全量广播一次，
 * 消息列表（Markdown 全文重排）被冲成渲染风暴。DeltaCoalescer 把「内容追加」类
 * 更新合并成每帧最多广播一次，非增量事件立即冲刷。调度函数注入假时钟直接断言。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { DeltaCoalescer } from '../src/pages/chat/chatDeltaCoalescer.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

test('连续多条 delta 只排一次冲刷，冲刷后脏标记清空', () => {
  let scheduled = 0;
  let fire: (() => void) | null = null;
  const coalescer = new DeltaCoalescer((flush) => {
    scheduled += 1;
    fire = flush;
    return () => undefined;
  });
  const notified: string[] = [];
  coalescer.notify = (id) => notified.push(id);

  for (const id of ['s1', 's1', 's2', 's1', 's3', 's2']) {
    coalescer.markDirty(id);
  }
  assert.equal(scheduled, 1, '多条 delta 只排一次冲刷');
  assert.equal(coalescer.hasDirty(), true);
  fire?.();
  assert.deepEqual(notified.sort(), ['s1', 's2', 's3']);
  assert.equal(coalescer.hasDirty(), false);
});

test('冲刷后再次 markDirty 会重新排队', () => {
  let runs = 0;
  let fire: (() => void) | null = null;
  const coalescer = new DeltaCoalescer((flush) => {
    runs += 1;
    fire = flush;
    return () => undefined;
  });
  coalescer.notify = () => undefined;
  coalescer.markDirty('s1');
  fire?.();
  coalescer.markDirty('s1');
  assert.equal(runs, 2, '两轮各排一次');
});

test('clear 移除单个会话的脏标记，不影响其它会话', () => {
  const coalescer = new DeltaCoalescer(() => () => undefined);
  const notified: string[] = [];
  coalescer.notify = (id) => notified.push(id);
  coalescer.markDirty('s1');
  coalescer.markDirty('s2');
  coalescer.clear('s1');
  coalescer.flush();
  assert.deepEqual(notified, ['s2']);
});

test('无脏会话时 flush 是空操作', () => {
  let calls = 0;
  const coalescer = new DeltaCoalescer(() => () => undefined);
  coalescer.notify = () => {
    calls += 1;
  };
  coalescer.flush();
  assert.equal(calls, 0);
});

test('接线守卫：发送流 / 续订阅 / 审批续跑的 onDelta 都走合并通知', () => {
  const src = read('pages/chat/ChatStreamStore.ts');
  assert.match(src, /patchStateDeferred\(targetId/, '发送与续订阅共用回合处理走合并通知');
  assert.match(src, /patchStateDeferred\(sessionId/, '审批续跑流的增量走合并通知');
  const occurrences = src.split('patchStateDeferred(').length - 1;
  assert.ok(occurrences >= 2, '全部流式增量入口都接了合并器');
});