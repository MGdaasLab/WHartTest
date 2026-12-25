/**
 * 侧栏顺序同步的回灌守卫（WHTEST-1624）：
 *
 * 旧实现用 Date.now() 毫秒时间戳比较「GET 发起时间」与「最近一次本地改动时间」，同毫秒内
 * 「先发起 GET、又拖拽落位」会被漏判成没有新改动，旧服务端值落地盖掉更新的本地拖拽。
 * 现在的守卫是单调递增序号：只要 GET 发起后发生过本地写（无论隔了多久、是否同毫秒），
 * 旧服务端值都不落地；此后发起的新 GET 用新快照，照常落地。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  navOrderServerValueMayApply,
  navOrderWriteSeqSnapshot,
  noteLocalNavOrderWrite,
} from '../src/host/navOrderGuard.ts';

test('GET 发起后没有本地改动：服务端值可以落地', () => {
  const seq = navOrderWriteSeqSnapshot();
  assert.equal(navOrderServerValueMayApply(seq), true);
});

test('GET 发起后有本地改动（含同毫秒竞态）：旧服务端值不得落地', () => {
  const seq = navOrderWriteSeqSnapshot();
  noteLocalNavOrderWrite(); // 本地拖拽落定（旧实现里与 GET 发起同一毫秒时挡不住）
  assert.equal(navOrderServerValueMayApply(seq), false);
});

test('守卫挡掉回灌之后发起的新 GET 用新快照：照常落地', () => {
  noteLocalNavOrderWrite();
  const seq = navOrderWriteSeqSnapshot();
  noteLocalNavOrderWrite();
  assert.equal(navOrderServerValueMayApply(seq), false);
  assert.equal(navOrderServerValueMayApply(navOrderWriteSeqSnapshot()), true);
});
