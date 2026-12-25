import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

// UI 自动化 / 测试用例 / 接口测试三个内置插件经 T2 桥调用平台模型（host.ai.complete）的等待语义回归。
// 原实现写死 300 秒总时长：AI 仍在正常流式输出时页面就报「RPC timeout: host.ai.complete」，而宿主侧还在
// 继续生成（用户报告）。现在的口径：超时只看「还在不在输出」——宿主按 callId 转发 evt topic
// `plugin.ai.progress`（start/delta/tool_call 各段，同一 callId ≥5 秒一次），插件收到首个进度后启用
// 240 秒静默计时器并逐次续期；从未有进度（旧宿主 / 非流式路径）只有 30 分钟总兜底。静默或总兜底到点
// 按 code='timeout' 失败并调 host.ai.cancel([callId]) 断掉宿主侧还在跑的流。
// 在 vm 沙箱里跑真实的 ui/bridge.js，用可控的时钟推进时间；这三个桥暴露的全局是 window.PLUGIN_BRIDGE。
// 宿主侧（PluginIframe.tsx）的转发逻辑按本文件末尾的「读源码 + 正则」口径钉住。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');

const PLUGINS = [
  { id: 'ui-automation', label: 'UI 自动化' },
  { id: 'test-cases', label: '测试用例' },
  { id: 'api-testing', label: '接口测试' },
] as const;

function bridgePath(pluginId: string): string {
  return pluginId === 'test-cases'
    ? path.join(repoRoot, 'bundled-plugins/test-cases/frontend/public/bridge.js')
    : path.join(repoRoot, `bundled-plugins/${pluginId}/ui/bridge.js`);
}

interface FakeTimer {
  cb: () => void;
  at: number;
  id: number;
}

type AiComplete = (params: Record<string, unknown>) => Promise<unknown>;
type Bridge = { aiComplete: AiComplete; startHandshake: () => void };

function loadBridge(pluginId: string) {
  let clock = 0;
  let nextId = 1;
  const timers: FakeTimer[] = [];
  const posted: Array<Record<string, unknown>> = [];
  const listeners: Array<(event: { data: unknown; ports?: unknown[]; source?: unknown }) => void> = [];
  const windowParent = { postMessage() {} };
  const port = {
    onmessage: null as null | ((event: { data: unknown }) => void),
    start() {},
    postMessage(msg: Record<string, unknown>) {
      posted.push(msg);
    },
  };
  const window: Record<string, unknown> = {
    addEventListener(_type: string, fn: (event: { data: unknown; ports?: unknown[]; source?: unknown }) => void) {
      listeners.push(fn);
    },
    setTimeout(cb: () => void, ms = 0) {
      const timer = { cb, at: clock + Number(ms), id: nextId };
      nextId += 1;
      timers.push(timer);
      return timer.id;
    },
    clearTimeout(id: number) {
      const idx = timers.findIndex((t) => t.id === id);
      if (idx >= 0) timers.splice(idx, 1);
    },
    parent: windowParent,
  };
  const document = { documentElement: { dataset: {}, style: { setProperty() {} } } };
  const context = vm.createContext({ window, document });
  vm.runInContext(
    fs.readFileSync(bridgePath(pluginId), 'utf8'),
    context,
  );
  const bridge = (window as { PLUGIN_BRIDGE: Bridge }).PLUGIN_BRIDGE;
  bridge.startHandshake();
  // 这三座桥校验 event.source === window.parent 才认 bridge.init。
  for (const fn of listeners) fn({ data: { v: 2, kind: 'bridge.init', token: 'token' }, ports: [port], source: windowParent });
  const reply = (message: Record<string, unknown>) => port.onmessage!({ data: message });
  // 宿主侧 plugin.ai.progress 的假事件：payload 只带 callId（契约口径）。
  const progress = (callId: string) =>
    port.onmessage!({ data: { v: 2, kind: 'evt', topic: 'plugin.ai.progress', payload: { callId } } });
  const advance = (ms: number) => {
    clock += ms;
    for (;;) {
      const due = timers.filter((t) => t.at <= clock).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      timers.splice(timers.indexOf(due), 1);
      due.cb();
    }
  };
  const request = () => posted.find((m) => m.kind === 'req' && m.method === 'host.ai.complete');
  return { bridge, posted, reply, progress, advance, request, pendingTimers: () => timers.length };
}

const microtasks = async (rounds = 4) => {
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
};

test('连续进度事件让调用存活超过 5 分钟（仍在流式输出就不判失败）；应答回来后计时器清掉', async () => {
  for (const { id, label } of PLUGINS) {
    const { bridge, reply, progress, advance, request, pendingTimers } = loadBridge(id);
    const outcome: string[] = [];
    bridge.aiComplete({ prompt: 'p', recordToChat: true }).then(
      () => outcome.push('resolved'),
      (err: Error & { code?: string }) => outcome.push(`rejected:${err.code}:${err.message}`),
    );
    await microtasks();
    const req = request();
    assert.equal(req?.method, 'host.ai.complete', label);
    const callId = String((req?.params as { callId?: string } | undefined)?.callId ?? '');
    assert.match(callId, /^[A-Za-z0-9_-]{1,64}$/, `${label}：callId 进宿主前合规`);

    // 流式输出持续了 6 分钟，每分钟一段进度：静默计时器逐次续期，调用一直活着（原先 300 秒总时长在这里就失败）
    for (let round = 0; round < 6; round += 1) {
      progress(callId);
      advance(60 * 1000);
      await microtasks();
      assert.deepEqual(outcome, [], `${label}：第 ${round + 1} 分钟仍在输出，没有判超时`);
    }

    // 模型答完了（宿主在流结束时应答一次）：正常拿到结果，静默计时器被清掉
    reply({ v: 2, kind: 'res', id: req?.id, ok: true, result: { text: 'ok' } });
    await microtasks();
    assert.deepEqual(outcome, ['resolved'], `${label}：应答回来后正常拿到结果`);
    assert.equal(pendingTimers(), 0, `${label}：应答回来后静默计时器清掉`);
  }
});

test('最后一次进度后停止输出：240 秒静默上限到点判 code=timeout，并对该 callId 发出 host.ai.cancel', async () => {
  for (const { id, label } of PLUGINS) {
    const { bridge, posted, progress, advance, request } = loadBridge(id);
    const errors: Array<Error & { code?: string }> = [];
    bridge.aiComplete({ prompt: 'p' }).catch((err: Error & { code?: string }) => {
      errors.push(err);
    });
    await microtasks();
    const callId = String((request()?.params as { callId?: string } | undefined)?.callId ?? '');
    progress(callId);
    await microtasks();

    advance(240 * 1000 - 1000);
    await microtasks();
    assert.deepEqual(errors, [], `${label}：静默还差 1 秒才到上限`);
    advance(1000);
    await microtasks();
    assert.equal(errors.length, 1, `${label}：停止输出 240 秒后按静默上限失败`);
    assert.equal(errors[0].code, 'timeout', `${label}：结局码可与「被停止」「被取消」区分`);
    assert.match(errors[0].message, /RPC timeout: host\.ai\.complete/);
    const cancel = posted.find((m) => m.kind === 'req' && m.method === 'host.ai.cancel') as
      | { params?: { callIds?: string[] } }
      | undefined;
    assert.ok(cancel, `${label}：静默超时后发出 host.ai.cancel`);
    assert.deepEqual([...(cancel?.params?.callIds ?? [])], [callId], `${label}：只取消本 callId`);
  }
});

test('超过 5 分钟仍在等宿主应答（从未有进度）不判失败；应答回来后计时器清掉', async () => {
  for (const { id, label } of PLUGINS) {
    const { bridge, reply, advance, request, pendingTimers } = loadBridge(id);
    const outcome: string[] = [];
    bridge.aiComplete({ prompt: 'p', recordToChat: true }).then(
      () => outcome.push('resolved'),
      (err: Error & { code?: string }) => outcome.push(`rejected:${err.code}:${err.message}`),
    );
    await microtasks();
    const req = request();

    // 首个进度事件前不启用静默计时器（兼容旧宿主 / 非流式路径）：5 分 1 秒仍不应判失败
    advance(5 * 60 * 1000 + 1000);
    await microtasks();
    assert.deepEqual(outcome, [], `${label}：超过 5 分钟仍在等宿主的应答，没有判超时`);
    assert.equal(pendingTimers(), 1, `${label}：总兜底计时器还在`);

    reply({ v: 2, kind: 'res', id: req?.id, ok: true, result: { text: 'ok' } });
    await microtasks();
    assert.deepEqual(outcome, ['resolved'], `${label}：应答回来后正常拿到结果`);
    assert.equal(pendingTimers(), 0, `${label}：应答回来后总兜底计时器清掉`);
  }
});

test('兜底是 30 分钟：从未有进度时到点才报 code=timeout（message 含 RPC timeout: host.ai.complete）', async () => {
  for (const { id, label } of PLUGINS) {
    const { bridge, posted, reply, advance, request } = loadBridge(id);
    const errors: Array<Error & { code?: string }> = [];
    bridge.aiComplete({ prompt: 'p' }).catch((err: Error & { code?: string }) => {
      errors.push(err);
    });
    await microtasks();
    const req = request()!;
    advance(30 * 60 * 1000 - 1000);
    await microtasks();
    assert.deepEqual(errors, [], `${label}：还差 1 秒才到上限`);
    advance(1000);
    await microtasks();
    assert.equal(errors.length, 1, `${label}：到上限仍没有应答才按超时失败`);
    assert.equal(errors[0].code, 'timeout', `${label}：结局码可与「被停止」「被取消」区分`);
    assert.match(errors[0].message, /RPC timeout: host\.ai\.complete/);
    // 本地等待上限到点（无论静默还是总兜底）都要收口宿主侧还在跑的流。
    const cancel = posted.find((m) => m.kind === 'req' && m.method === 'host.ai.cancel') as
      | { params?: { callIds?: string[] } }
      | undefined;
    assert.ok(cancel, `${label}：总兜底到点后发出 host.ai.cancel`);
    const callId = String((req.params as { callId?: string }).callId ?? '');
    assert.deepEqual([...(cancel?.params?.callIds ?? [])], [callId], `${label}：只取消本 callId`);
    // 已经超时的调用：之后宿主的应答再回来也不会再触发任何处理
    reply({ v: 2, kind: 'res', id: req.id, ok: true, result: { text: 'late' } });
    await microtasks();
    assert.equal(errors.length, 1, `${label}：迟到应答不再处理`);
    assert.equal(errors[0].code, 'timeout');
  }
});

test('plugin_ai_stopped / plugin_ai_cancelled 错误码原样透传', async () => {
  for (const { id, label } of PLUGINS) {
    for (const errorCode of ['plugin_ai_stopped', 'plugin_ai_cancelled']) {
      const { bridge, reply, request } = loadBridge(id);
      const outcome: Array<string | undefined> = [];
      bridge.aiComplete({ prompt: 'p' }).then(
        () => outcome.push('resolved'),
        (err: Error & { code?: string }) => outcome.push(err.code),
      );
      await microtasks();
      reply({
        v: 2,
        kind: 'res',
        id: request()?.id,
        ok: false,
        error: {
          code: errorCode,
          message: errorCode === 'plugin_ai_stopped' ? '已在 AI 对话中停止生成。' : '已取消生成。',
        },
      });
      await microtasks();
      assert.deepEqual(outcome, [errorCode], `${label}：${errorCode} 原样透传`);
    }
  }
});

test('等待语义常量、既有收口与宿主转发逻辑按源码钉住', () => {
  for (const { id } of PLUGINS) {
    const source = fs.readFileSync(bridgePath(id), 'utf8');
    assert.match(source, /const AI_COMPLETE_MAX_WAIT_MS = 30 \* 60 \* 1000;/);
    assert.match(source, /const AI_COMPLETE_IDLE_MS = 240 \* 1000;/);
    assert.match(source, /rpc\('host\.ai\.complete', params, AI_COMPLETE_MAX_WAIT_MS\)/);
    assert.doesNotMatch(source, /300000/, `${id}：不再有写死的 5 分钟上限`);
  }
  // test-cases 的既有收口（pluginAiBridge.test.ts 也钉了）：timeout → cancelAiCalls([callId]) 不得破坏。
  const casesBridge = fs.readFileSync(bridgePath('test-cases'), 'utf8');
  assert.match(casesBridge, /err\.code === 'timeout'[\s\S]{0,300}?cancelAiCalls\(\[callId\]\)/);

  // 宿主侧转发：仅 callId 非空才发、仅流式进度载荷（start/delta/tool_call）才发、按 callId ≥5 秒节流、调用结束清理。
  const iframe = fs.readFileSync(path.join(repoRoot, 'apps/web/src/host/PluginIframe.tsx'), 'utf8');
  assert.match(iframe, /topic: 'plugin\.ai\.progress'/);
  assert.match(iframe, /const PLUGIN_AI_PROGRESS_MIN_INTERVAL_MS = 5000;/);
  assert.match(
    iframe,
    /callId && \(evType === 'start' \|\| evType === 'delta' \|\| evType === 'tool_call'\)/,
    '只有带 callId 的流式进度载荷才转发',
  );
  assert.match(
    iframe,
    /lastSentAt === undefined \|\|[\s\S]{0,80}?now - lastSentAt >= PLUGIN_AI_PROGRESS_MIN_INTERVAL_MS/,
    '同一 callId 两次转发至少间隔 5 秒（首个进度立即发）',
  );
  assert.match(iframe, /aiProgressSentAtRef\.current\.delete\(callId\)/, '调用结束时清理节流表');
});
