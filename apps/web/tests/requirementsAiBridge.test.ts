import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

// 需求管理插件 · 经桥调用平台模型（host.ai.complete）的等待方式（大文档 AI 拆解被 5 分钟超时判失败）。
// 原实现写死 300 秒：大文档拆解仍在正常流式输出时就被判成 RPC timeout，任务记成失败、刷新后弹窗空白。
// 现在桥只兜底「应答一直没回来」：宿主有 180 秒静默看门狗、服务端有整回合预算，卡死由它们负责。
// 在 vm 沙箱里跑真实的 ui/bridge.js，用可控的时钟推进时间；结局码的区分同时由 formatAiError 的用例覆盖
// （requirementsSplitDrafts.test.ts）。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, '../../../bundled-plugins/requirements/frontend');
const legacyUiDir = path.join(frontendDir, 'src', 'legacy');

interface FakeTimer {
  cb: () => void;
  at: number;
  id: number;
}

type AiComplete = (params: Record<string, unknown>) => Promise<unknown>;

function loadBridge() {
  let clock = 0;
  let nextId = 1;
  const timers: FakeTimer[] = [];
  const posted: Array<Record<string, unknown>> = [];
  const listeners: Array<(event: { data: unknown }) => void> = [];
  const port = {
    onmessage: null as null | ((event: { data: unknown }) => void),
    start() {},
    postMessage(msg: Record<string, unknown>) {
      posted.push(msg);
    },
  };
  const window: Record<string, unknown> = {
    addEventListener(_type: string, fn: (event: { data: unknown }) => void) {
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
    parent: { postMessage() {} },
  };
  const document = { documentElement: { dataset: {}, style: { setProperty() {} } } };
  const context = vm.createContext({ window, document });
  vm.runInContext(fs.readFileSync(path.join(frontendDir, 'public', 'bridge.js'), 'utf8'), context);
  const bridge = (window as {
    REQ_BRIDGE: {
      aiComplete: AiComplete;
      startHandshake: () => void;
      onDataChanged: (fn: (payload: Record<string, unknown>) => void) => () => void;
    };
  }).REQ_BRIDGE;
  bridge.startHandshake();
  for (const fn of listeners) fn({ source: window.parent, data: { v: 2, kind: 'bridge.init', token: 'token' }, ports: [port] });
  const reply = (message: Record<string, unknown>) => port.onmessage!({ data: message });
  const advance = (ms: number) => {
    clock += ms;
    for (;;) {
      const due = timers.filter((t) => t.at <= clock).sort((a, b) => a.at - b.at)[0];
      if (!due) break;
      timers.splice(timers.indexOf(due), 1);
      due.cb();
    }
  };
  return { bridge, posted, reply, advance, pendingTimers: () => timers.length };
}

const microtasks = async (rounds = 4) => {
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
};

test('a split that keeps streaming for more than five minutes is no longer failed by the plugin bridge', async () => {
  const { bridge, posted, reply, advance, pendingTimers } = loadBridge();
  const outcome: string[] = [];
  const call = bridge.aiComplete({ systemPrompt: 's', prompt: 'p', enablePluginReadTools: true });
  call.then(
    () => outcome.push('resolved'),
    (err: Error & { code?: string }) => outcome.push('rejected:' + err.code + ':' + err.message),
  );
  await microtasks();
  const request = posted.find((m) => m.kind === 'req');
  assert.equal(request?.method, 'host.ai.complete');
  assert.equal((request?.params as { prompt: string } | undefined)?.prompt, 'p');

  // 流式输出持续了 5 分 1 秒：原先写死的 300 秒在这里就判失败了
  advance(5 * 60 * 1000 + 1000);
  await microtasks();
  assert.deepEqual(outcome, [], '超过 5 分钟仍在等宿主的应答，没有判超时');
  assert.equal(pendingTimers(), 1, '兜底计时器还在');

  // 模型这次答完了（宿主在流结束时应答一次）：正常拿到结果
  reply({ v: 2, kind: 'res', id: request?.id, ok: true, result: { text: '{"modules":[]}', chatSessionId: 'chat-1' } });
  await microtasks();
  assert.deepEqual(outcome, ['resolved']);
  assert.equal(pendingTimers(), 0, '应答回来后兜底计时器清掉');
});

test('the backstop is 30 minutes (twice the default server turn budget) and reports a distinguishable timeout', async () => {
  const { bridge, posted, reply, advance, pendingTimers } = loadBridge();
  const errors: Array<Error & { code?: string }> = [];
  bridge.aiComplete({ prompt: 'p' }).catch((err: Error & { code?: string }) => {
    errors.push(err);
  });
  await microtasks();
  const request = posted.find((m) => m.kind === 'req')!;
  advance(30 * 60 * 1000 - 1000);
  await microtasks();
  assert.deepEqual(errors, [], '还差 1 秒才到上限');
  advance(1000);
  await microtasks();
  assert.equal(errors.length, 1, '到上限仍没有应答才按超时失败');
  assert.equal(errors[0].code, 'timeout', '结局码可与「被停止」「被取消」区分');
  assert.match(errors[0].message, /RPC timeout: host\.ai\.complete/);
  // 本地等待到点后桥会主动取消宿主侧仍在跑的流（避免后台暗跑）；取消请求自带 15s 兜底计时器。
  const cancelReq = posted.find((m) => m.kind === 'req' && m.method === 'host.ai.cancel');
  assert.ok(cancelReq, 'timeout must ask the host to cancel the in-flight stream');
  assert.equal((cancelReq?.params as { callIds?: string[] }).callIds?.length, 1);
  assert.ok(pendingTimers() >= 1);
  // 已经超时的调用：之后宿主的应答再回来也不会再触发任何处理
  reply({ v: 2, kind: 'res', id: request.id, ok: true, result: { text: 'late' } });
  await microtasks();
  assert.equal(errors.length, 1);
  assert.equal(errors[0].code, 'timeout');
});

test('stopped and cancelled outcomes reach the page with their own codes; other failures keep the host error', async () => {
  const run = async (errorCode: string, message: string) => {
    const { bridge, posted, reply } = loadBridge();
    const outcome: Array<string | undefined> = [];
    bridge.aiComplete({ prompt: 'p' }).then(
      () => outcome.push('resolved'),
      (err: Error & { code?: string }) => outcome.push(err.code),
    );
    await microtasks();
    reply({
      v: 2,
      kind: 'res',
      id: posted.find((m) => m.kind === 'req')?.id,
      ok: false,
      error: { code: errorCode, message },
    });
    await microtasks();
    return outcome[0];
  };
  assert.equal(await run('plugin_ai_stopped', '已在 AI 对话中停止生成。'), 'plugin_ai_stopped');
  assert.equal(await run('plugin_ai_cancelled', '已取消生成。'), 'plugin_ai_cancelled');
  // 宿主看门狗 / 其它失败是 INTERNAL_ERROR：页面按原始错误信息展示，不冒充停止或取消
  assert.equal(await run('INTERNAL_ERROR', '模型调用超时（长时间没有响应）。'), 'INTERNAL_ERROR');
});

test('host.dataChanged notices reach onDataChanged listeners; other topics and unsubscribe do not', () => {
  // t-1174：AI 工具写需求数据后宿主经桥推 host.dataChanged（单向 evt，不走 RPC），
  // 插件页订阅它静默重拉列表；其它主题不误触发，退订后不再回调。
  const { bridge, reply } = loadBridge();
  const seen: Array<Record<string, unknown>> = [];
  const off = bridge.onDataChanged((payload) => seen.push(payload));
  reply({
    v: 2,
    kind: 'evt',
    topic: 'host.dataChanged',
    payload: { pluginId: 'com.wharttest.requirements', reason: 'ai_tool' },
  });
  assert.deepEqual(seen, [{ pluginId: 'com.wharttest.requirements', reason: 'ai_tool' }]);
  reply({ v: 2, kind: 'evt', topic: 'host.slot', payload: { slot: 'project.overview.card', w: 4, h: 3 } });
  assert.equal(seen.length, 1, '其它主题不误触发');
  off();
  reply({ v: 2, kind: 'evt', topic: 'host.dataChanged', payload: { pluginId: 'com.wharttest.requirements', reason: 'ai_tool' } });
  assert.equal(seen.length, 1, '退订后不再回调');
});

test('every page-initiated AI feature hands off to chat (or is the interim commit-impact bridge); no fixed timeout', () => {
  // WHTEST-1524 全量转交：差异分析 / 需码对照（CompareWorkbench）与文档评审（runStore）都改为
  // 「转交对话执行」——页面组装指令数据段并 openChat，分析与落库由对话侧工具完成；
  // 旧 legacy DOM 控制器已随 React 重构删除，「生成用例」入口已整体下线（无任何转交入口残留）。
  const pageDir = path.join(frontendDir, 'src', 'pages', 'requirements');
  const walk = (dir: string): string[] => {
    const out: string[] = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) out.push(...walk(full));
      else if (/\.(ts|tsx|js)$/.test(entry.name)) out.push(full);
    }
    return out;
  };
  const sources = walk(pageDir);
  // 全量转交收口：页面组件里不再有任何 aiComplete 调用（提交影响分析也已转交对话侧工具）。
  // utils/commitImpact.js 的旧编排器已无调用方（CI.analyze 不再被 runImpact 引用），其清理
  // 随需求插件重构一并处理（该区域属重构范围）。
  const aiCompleteFiles = sources.filter(
    (f) => /aiComplete\(/.test(fs.readFileSync(f, 'utf8')) && !f.includes(`${path.sep}utils${path.sep}`),
  );
  assert.deepEqual(aiCompleteFiles, [], '页面组件不得保留任何 aiComplete 自收路径');
  // 提交影响分析也已转交（commit_impact 占位 + 指令模板）；查重合并前端入口已随按钮一并下线。
  assert.match(
    fs.readFileSync(path.join(pageDir, 'components/CompareWorkbench.tsx'), 'utf8'),
    /AH\.buildPrompt\(\s*'commit_impact'/,
  );
  // 四个已转交入口都以 AH.buildPrompt 组装指令：对照 / 差异 / 评审 / 代码差异说明（生成用例入口已下线）
  for (const [file, kind] of [
    ['components/CompareWorkbench.tsx', 'doc_diff'],
    ['components/CompareWorkbench.tsx', 'align'],
    ['components/CompareWorkbench.tsx', 'code_doc'],
    ['components/review/runStore.ts', 'review'],
  ] as Array<[string, string]>) {
    const src = fs.readFileSync(path.join(pageDir, file), 'utf8');
    assert.match(src, new RegExp('\\w+\\.buildPrompt\\(\\s*\'' + kind + '\''), `${file} 必须用转交模板组装 ${kind} 指令`);
    assert.match(src, /openChat\(prompt, true, \{/, `${file} 打开宿主对话自动发送（系统会话：标题 + 工具白名单）`);
  }
  // 页面侧没有另写一套固定超时（拆解时代的 300 秒教训）。
  for (const f of sources) {
    assert.doesNotMatch(fs.readFileSync(f, 'utf8'), /300000/, '页面侧没有另写一套固定超时');
  }
  // 页内直调清零（代码差异说明是最后一个）：生成不再经 host.project.changeDoc 原地等一次性模型，
  // 只保留 generate:false 读路径（转交后回读刷新用）。
  for (const f of sources) {
    assert.doesNotMatch(
      fs.readFileSync(f, 'utf8'),
      /host\.project\.changeDoc[\s\S]{0,400}?generate:\s*true/,
      f + ' 不得页内直调差异说明生成',
    );
  }
});
