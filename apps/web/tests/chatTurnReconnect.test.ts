/**
 * WHTEST-994 回归（续订阅链路韧性）：续订阅连接本身会被链路掐断（代理读超时 / 网络瞬断 /
 * 休眠唤醒），被掐的只是「观看通道」，服务端回合仍在继续。修复前这条链路是一次性的——
 * 无头实测：刷新 → 续流增长 → 掐断连接 → 页面定格在半截 40s 不动，服务端早已完成；
 * 既不按序号重试续订阅，也不向会话详情核对终局。
 *
 * 这里的判定已收口在零依赖叶子 chatTurnEvents（ChatStreamStore 按计划执行）：
 * - 截断 ≠ 回合停止：收到过事件后的连接层失败/截断按已应用 seq 重试，保持续流；
 * - 预算耗尽 / 服务端回合已清理：reconcile 拉会话详情核对真实终局（完整落盘 → 落定；
 *   已停止 → 对齐；仍在生成 → 再给机会），禁止把还在生成的回合误标「已停止」；
 * - 既有口径不回退：用户停止 / 页面卸载 / 首次打开没有回合 / 截断重连没接上，收尾不变。
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  planResumeRetry,
  resumeRetryDelayMs,
  RESUME_MAX_ATTEMPTS,
  RESUME_RUNNING_RECONCILE_MAX,
} from '../src/pages/chat/chatTurnEvents.ts';

const cutMidStream = {
  outcome: 'interrupted' as const,
  sawTurnEvents: true,
  signalAborted: false,
  documentUnloading: false,
  afterInterrupt: false,
};

test('【修复前可复现】刷新接回后回放/跟随连接被掐断：按已应用 seq 重试续订阅，而不是定格或误标已停止', () => {
  const plan = planResumeRetry({ ...cutMidStream, attempt: 1 });
  assert.deepEqual(plan, { kind: 'retry' }, '回放增长中被掐断的第一反应是重试续订阅');
  // 一再被掐也持续重试，直到预算耗尽才核对终局——重试期间绝不定格、绝不就地「已停止」。
  for (let attempt = 1; attempt < RESUME_MAX_ATTEMPTS; attempt += 1) {
    assert.deepEqual(planResumeRetry({ ...cutMidStream, attempt }), { kind: 'retry' });
  }
  assert.deepEqual(planResumeRetry({ ...cutMidStream, attempt: RESUME_MAX_ATTEMPTS }), {
    kind: 'reconcile',
  });
});

test('【修复前可复现】回放还没到就被掐断（一个事件都没收到）：同样重试，预算耗尽才核对', () => {
  const silentCut = { ...cutMidStream, sawTurnEvents: false, outcome: 'failed' as const };
  assert.deepEqual(planResumeRetry({ ...silentCut, attempt: 1 }), { kind: 'retry' });
  assert.deepEqual(planResumeRetry({ ...silentCut, attempt: RESUME_MAX_ATTEMPTS }), {
    kind: 'give-up',
    alignStopped: false,
  }, '刷新链路预算耗尽维持既有口径：不误标已停止');
});

test('收到过事件后服务端回合已清理（idle）：拉会话详情核对真实终局', () => {
  assert.deepEqual(planResumeRetry({ ...cutMidStream, outcome: 'idle', attempt: 2 }), {
    kind: 'reconcile',
  });
});

test('终局已由事件回调落定（done/stopped）：不再重试、不再动作', () => {
  assert.deepEqual(planResumeRetry({ ...cutMidStream, outcome: 'completed', attempt: 1 }), {
    kind: 'give-up',
    alignStopped: false,
  });
});

test('用户停止（signal 已 aborted）：按「已停止」对齐，与既有口径一致', () => {
  assert.deepEqual(
    planResumeRetry({ ...cutMidStream, signalAborted: true, attempt: 1 }),
    { kind: 'give-up', alignStopped: true },
  );
});

test('页面正在卸载：不重试也不改状态（刷新由下个页面接手）', () => {
  assert.deepEqual(
    planResumeRetry({ ...cutMidStream, documentUnloading: true, attempt: 1 }),
    { kind: 'give-up', alignStopped: false },
  );
});

test('首次打开页面没有进行中的回合（idle 且没收到事件）：静默返回，不误标', () => {
  assert.deepEqual(
    planResumeRetry({
      outcome: 'idle',
      sawTurnEvents: false,
      signalAborted: false,
      documentUnloading: false,
      attempt: 1,
      afterInterrupt: false,
    }),
    { kind: 'give-up', alignStopped: false },
  );
});

test('发送流被掐后的重连（afterInterrupt）没接上：维持既有「已停止」对齐口径', () => {
  const base = {
    sawTurnEvents: false,
    signalAborted: false,
    documentUnloading: false,
    afterInterrupt: true,
  };
  assert.deepEqual(
    planResumeRetry({ ...base, outcome: 'idle', attempt: 1 }),
    { kind: 'give-up', alignStopped: true },
  );
  assert.deepEqual(
    planResumeRetry({ ...base, outcome: 'failed', attempt: RESUME_MAX_ATTEMPTS }),
    { kind: 'give-up', alignStopped: true },
  );
});

test('接上后的重连再被掐断：重试预算内续流，耗尽后 reconcile 核对（不把仍在生成的回合标成已停止）', () => {
  const base = { ...cutMidStream, afterInterrupt: true };
  assert.deepEqual(planResumeRetry({ ...base, attempt: 1 }), { kind: 'retry' });
  assert.deepEqual(planResumeRetry({ ...base, attempt: RESUME_MAX_ATTEMPTS }), {
    kind: 'reconcile',
  });
});

test('重试退避：400ms 起指数增长，封顶 3.2s', () => {
  assert.equal(resumeRetryDelayMs(1), 400);
  assert.equal(resumeRetryDelayMs(2), 800);
  assert.equal(resumeRetryDelayMs(3), 1600);
  assert.equal(resumeRetryDelayMs(4), 3200);
  assert.equal(resumeRetryDelayMs(5), 3200);
  assert.equal(resumeRetryDelayMs(99), 3200);
});

test('预算常量：重试与「仍在生成」的核对都有界，不会无限循环', () => {
  assert.ok(RESUME_MAX_ATTEMPTS >= 2);
  assert.ok(RESUME_RUNNING_RECONCILE_MAX >= 1);
});
