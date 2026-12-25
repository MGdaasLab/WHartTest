import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  PLUGIN_SETUP_RPC_TIMEOUT_MS,
  classifyPluginSetup,
  createPluginSetupDeadline,
  localizePluginSetup,
  pluginSetupCopy,
  pluginSetupOutcome,
  pluginSetupRpcTimeoutMessage,
  type PluginSetupReason,
} from '../src/pages/plugin-market/PluginMarket.setup.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const read = (relative: string): string =>
  fs.readFileSync(path.resolve(__dirname, '..', 'src', relative), 'utf8');

// ---------------------------------------------------------------------------
// WHTEST-904：失败要能区分「超时 / 依赖缺失 / 其它」，并且给出下一步。
// ---------------------------------------------------------------------------

test('classifyPluginSetup maps state + phase + errorCode to a stable reason', () => {
  const cases: Array<[Record<string, unknown>, PluginSetupReason]> = [
    [{}, 'idle'],
    [null, 'idle'],
    [undefined, 'idle'],
    [{ state: 'ready' }, 'ready'],
    [{ state: 'ready', missing: [] }, 'ready'],
    // 第二张截图：服务端重启后状态回到 idle，依赖仍探测不到。
    [{ state: 'idle', missing: ['sherpa-onnx'] }, 'missing'],
    [{ state: 'skipped', missing: ['sherpa-onnx'] }, 'missing'],
    [{ state: 'ready', missing: ['sherpa-onnx'] }, 'missing'],
    [{ state: 'skipped', setupAction: 'setup' }, 'skipped'],
    [{ state: 'installing', phase: 'probing' }, 'probing'],
    [{ state: 'installing', phase: 'installing', missing: ['sherpa-onnx'] }, 'installing'],
    [{ state: 'installing', missing: ['sherpa-onnx'] }, 'installing'],
    [{ state: 'installing', phase: 'reloading' }, 'reloading'],
    [{ state: 'initializing' }, 'initializing'],
    [
      { state: 'failed', errorCode: 'runtime_env_timeout', error: '环境操作超时（>600 秒），已中止执行。' },
      'timeout',
    ],
    [{ state: 'failed', errorCode: 'runtime_env_install_failed' }, 'install_failed'],
    [{ state: 'failed', errorCode: 'runtime_env_init_failed' }, 'init_failed'],
    [{ state: 'failed', errorCode: 'runtime_env_busy' }, 'busy'],
    [{ state: 'failed', errorCode: 'some_new_code', error: 'boom' }, 'failed'],
    [{ state: 'failed', missing: ['sherpa-onnx'] }, 'failed'],
    [{ state: 'something-new', missing: ['sherpa-onnx'] }, 'missing'],
  ];
  for (const [status, expected] of cases) {
    assert.equal(classifyPluginSetup(status as never), expected, JSON.stringify(status));
  }
});

test('classifyPluginSetup falls back to the server sentence when errorCode is absent (older servers)', () => {
  const cases: Array<[string, PluginSetupReason]> = [
    ['环境操作超时（>180 秒），已中止执行。下载大依赖包或网络较慢时，可调大安装超时后重试。', 'timeout'],
    ['安装依赖失败（exit=1），请查看任务日志排查网络或包名版本。', 'install_failed'],
    ['安装依赖异常：TimeoutError: timed out', 'install_failed'],
    ['初始化插件隔离虚拟环境失败（exit=1）。', 'init_failed'],
    ['已有环境依赖变更任务正在执行，请等待完成后重试。', 'busy'],
    ['插件 setup 执行出错', 'failed'],
  ];
  for (const [error, expected] of cases) {
    assert.equal(classifyPluginSetup({ state: 'failed', error }), expected, error);
  }
  // 错误码只认表里的自有键：constructor / toString 这类原型键名不能被当成已知原因。
  assert.equal(classifyPluginSetup({ state: 'failed', errorCode: 'constructor', error: 'x' }), 'failed');
  assert.equal(classifyPluginSetup({ state: 'failed', errorCode: 'toString', error: 'x' }), 'failed');
});

test('every actionable reason has paired zh/en copy with a concrete next step', () => {
  const inProgress: PluginSetupReason[] = ['probing', 'installing', 'reloading', 'initializing'];
  const needsRetry: PluginSetupReason[] = ['missing', 'skipped', 'timeout', 'install_failed', 'init_failed', 'busy', 'failed'];
  for (const reason of [...inProgress, ...needsRetry]) {
    const zh = pluginSetupCopy(reason, 'zh', { packages: ['sherpa-onnx'], detail: 'boom' });
    const en = pluginSetupCopy(reason, 'en', { packages: ['sherpa-onnx'], detail: 'boom' });
    assert.ok(zh && en, reason);
    assert.ok(zh.title && en.title, reason);
    assert.notEqual(zh.title, en.title, reason);
    if (inProgress.includes(reason)) {
      assert.equal(zh.hint, '', reason);
      assert.equal(en.hint, '', reason);
      continue;
    }
    assert.ok(zh.hint && en.hint, reason);
    assert.notEqual(zh.hint, en.hint, reason);
  }
  // 「超时」「安装失败」指向环境变量 / 镜像源 / 任务日志，缺依赖指向重试与镜像源。
  const timeoutZh = pluginSetupCopy('timeout', 'zh')?.hint ?? '';
  const timeoutEn = pluginSetupCopy('timeout', 'en')?.hint ?? '';
  assert.match(timeoutZh, /重试/);
  assert.match(timeoutZh, /WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS/);
  assert.match(timeoutZh, /环境依赖/);
  assert.match(timeoutEn, /Retry/);
  assert.match(timeoutEn, /WHARTTEST_PLUGIN_DEP_INSTALL_TIMEOUT_SECONDS/);
  assert.match(timeoutEn, /Settings → Runtime/);
  const installFailed = pluginSetupCopy('install_failed', 'zh')?.hint ?? '';
  assert.match(installFailed, /镜像源/);
  assert.match(installFailed, /任务日志/);
  const missing = pluginSetupCopy('missing', 'zh', { packages: ['sherpa-onnx'] })?.title ?? '';
  assert.match(missing, /sherpa-onnx/);
  assert.match(pluginSetupCopy('missing', 'en', { packages: ['sherpa-onnx'] })?.title ?? '', /sherpa-onnx/);
  // 归不了因的失败带上服务端原句；没有要说的原因返回 null。
  assert.match(pluginSetupCopy('failed', 'en', { detail: 'boom' })?.title ?? '', /boom/);
  assert.equal(pluginSetupCopy('idle', 'zh'), null);
  assert.equal(pluginSetupCopy('ready', 'en'), null);
});

test('localizePluginSetup replaces message / error with localized copy and keeps the server sentence', () => {
  // 第一张截图：超时。中文看结论 + 下一步，英文不再看到中文句子；原句留在 errorDetail。
  const timeout = {
    pluginId: 'com.wharttest.voice-input',
    state: 'failed',
    phase: 'failed',
    error: '环境操作超时（>180 秒），已中止执行。',
    errorCode: 'runtime_env_timeout',
    jobId: 'rtenv-940da3f7ed',
  };
  const zh = localizePluginSetup(timeout, 'zh');
  const en = localizePluginSetup(timeout, 'en');
  assert.equal(zh?.reason, 'timeout');
  assert.match(zh?.error ?? '', /安装超时/);
  assert.match(zh?.error ?? '', /重试/);
  assert.equal(zh?.errorDetail, '环境操作超时（>180 秒），已中止执行。');
  assert.equal(zh?.jobId, 'rtenv-940da3f7ed');
  assert.equal(zh?.state, 'failed');
  assert.equal(zh?.errorCode, 'runtime_env_timeout');
  assert.equal(en?.reason, 'timeout');
  assert.match(en?.error ?? '', /timed out/);
  assert.doesNotMatch(en?.error ?? '', /[\u4e00-\u9fff]/);
  assert.ok(zh?.hint && en?.hint);

  // 第二张截图：idle + 依赖探测不到。服务端没有话，宿主补上「未检测到 … + 重试 / 镜像源」。
  const idle = { state: 'idle', missing: ['sherpa-onnx'], message: '', packages: ['sherpa-onnx'] };
  const idleZh = localizePluginSetup(idle, 'zh');
  const idleEn = localizePluginSetup(idle, 'en');
  assert.equal(idleZh?.reason, 'missing');
  assert.match(idleZh?.message ?? '', /未检测到运行依赖：sherpa-onnx/);
  assert.match(idleZh?.message ?? '', /重试安装/);
  assert.equal(idleZh?.messageDetail, '');
  assert.equal(idleZh?.missing?.[0] as string, 'sherpa-onnx');
  assert.match(idleEn?.message ?? '', /not detected: sherpa-onnx/);
  assert.doesNotMatch(idleEn?.message ?? '', /[\u4e00-\u9fff]/);

  // 进行中：受理后的 probing 也有话，不依赖服务端的中文句子。
  const probing = localizePluginSetup({ state: 'installing', phase: 'probing', message: '正在检查运行依赖…' }, 'en');
  assert.equal(probing?.reason, 'probing');
  assert.match(probing?.message ?? '', /Checking runtime dependencies/);
  assert.equal(probing?.hint, '');

  // 归不了因的不动服务端字段，只补 reason。
  const ready = { state: 'ready', message: '插件依赖与资源已就绪', missing: [] };
  assert.deepEqual(localizePluginSetup(ready, 'en'), { ...ready, reason: 'ready', hint: '' });
  assert.equal(localizePluginSetup(null, 'zh'), null);
  assert.equal(localizePluginSetup(undefined, 'zh'), undefined);
  // 入参不被改写。
  assert.equal('reason' in timeout, false);
});

test('pluginSetupOutcome picks tone and kind for the market toasts', () => {
  const provisioning = pluginSetupOutcome({ state: 'installing', phase: 'probing' }, 'zh');
  assert.equal(provisioning.kind, 'provisioning');
  assert.equal(provisioning.tone, 'info');

  const ok = pluginSetupOutcome({ state: 'ready' }, 'en');
  assert.equal(ok.kind, 'ok');
  assert.equal(ok.tone, 'success');

  const missing = pluginSetupOutcome({ state: 'skipped', missing: ['sherpa-onnx'] }, 'zh');
  assert.equal(missing.kind, 'issue');
  assert.equal(missing.tone, 'warning');
  assert.match(missing.title, /sherpa-onnx/);

  const timeout = pluginSetupOutcome({ state: 'failed', errorCode: 'runtime_env_timeout' }, 'en');
  assert.equal(timeout.kind, 'issue');
  assert.equal(timeout.tone, 'error');
  assert.match(timeout.title, /timed out/);
  // 启用接口没带 setup（旧服务端 / 无依赖插件）不报问题。
  assert.equal(pluginSetupOutcome(undefined, 'zh').kind, 'ok');
});

// ---------------------------------------------------------------------------
// WHTEST-904：重试不让桥的 RPC 一直挂着。
// ---------------------------------------------------------------------------

test('createPluginSetupDeadline aborts at the deadline and can be disposed', async () => {
  assert.ok(PLUGIN_SETUP_RPC_TIMEOUT_MS > 0 && PLUGIN_SETUP_RPC_TIMEOUT_MS < 15_000);
  const deadline = createPluginSetupDeadline(20);
  assert.equal(deadline.expired(), false);
  // 等的是这一定时器本身到期（被测行为），20ms 的预算再留一点调度余量。
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(deadline.expired(), true);
  assert.equal(deadline.signal.aborted, true);

  const disposed = createPluginSetupDeadline(20);
  disposed.dispose();
  await new Promise((resolve) => setTimeout(resolve, 60));
  assert.equal(disposed.expired(), false);
  assert.equal(disposed.signal.aborted, false);
});

test('pluginSetupRpcTimeoutMessage is paired and tells the user the install may still be running', () => {
  const zh = pluginSetupRpcTimeoutMessage('host.plugin.retrySetup', 'zh');
  const en = pluginSetupRpcTimeoutMessage('host.plugin.retrySetup', 'en');
  assert.match(zh, /后台进行/);
  assert.match(zh, /刷新/);
  assert.match(en, /background/);
  assert.match(en, /Refresh/);
  assert.doesNotMatch(en, /[\u4e00-\u9fff]/);
  assert.notEqual(
    pluginSetupRpcTimeoutMessage('host.plugin.setup', 'zh'),
    zh,
    '状态查询超时不必说「安装可能仍在进行」',
  );
});

test('host bridge and market page are wired to the shared setup copy (WHTEST-904)', () => {
  // 用字符串拼正则：字面量里的 <T = unknown> 会被当成泛型参数，node 的类型剥离解析不了。
  const pattern = (source: string) => new RegExp(source);
  const iframe = read('host/PluginIframe.tsx');
  // 两个 RPC 都经同一个带上限的请求函数，应答都过本地化。
  assert.match(
    iframe,
    pattern('const requestPluginSetup = async <T = unknown>\\([\\s\\S]*?createPluginSetupDeadline\\(\\)'),
  );
  assert.match(
    iframe,
    pattern(
      "if \\(method === 'host\\.plugin\\.setup'\\) \\{" +
        '[\\s\\S]*?requestPluginSetup<[\\s\\S]*?/setup-status[\\s\\S]*?localizePluginSetup\\(status, languageRef\\.current\\)',
    ),
  );
  assert.match(
    iframe,
    pattern(
      "if \\(method === 'host\\.plugin\\.retrySetup'\\) \\{" +
        '[\\s\\S]*?requestPluginSetup<[\\s\\S]*?/setup-retry[\\s\\S]*?localizePluginSetup\\(',
    ),
  );
  assert.ok(iframe.includes("'plugin_setup_rpc_timeout'"));

  const page = read('pages/plugin-market/PluginMarketPage.tsx');
  assert.ok((page.match(/pluginSetupOutcome\(/g) ?? []).length >= 2, '启用与离线安装后启用都要按结果提示');
  assert.ok(page.includes('t.toasts.enabledSetupIssue('));
  assert.ok(page.includes('t.toasts.offlineInstalledSetupIssue('));

  // 只数字典本体（接口声明里还有一处同名签名）。
  const i18nSource = read('pages/plugin-market/PluginMarket.i18n.ts');
  const i18n = i18nSource.slice(i18nSource.indexOf('export const PLUGIN_MARKET_I18N'));
  for (const key of ['enabledSetupIssue', 'offlineInstalledSetupIssue']) {
    assert.equal((i18n.match(new RegExp(key + ': \\(', 'g')) ?? []).length, 2, key + ' 须中英成对');
  }
});

test('契约文档写明依赖准备 RPC 的受理语义与稳定字段 (WHTEST-904)', () => {
  const contractDoc = fs.readFileSync(
    path.resolve(__dirname, '../../../docs/前端插件契约.md'),
    'utf8',
  );
  const start = contractDoc.indexOf('**插件依赖准备的状态与重试**');
  assert.ok(start >= 0, 'FRONTEND-PLUGIN-CONTRACT.md §5 没有 host.plugin.setup / host.plugin.retrySetup');
  const section = contractDoc.slice(start, start + 2500);
  for (const token of [
    'host.plugin.setup',
    'host.plugin.retrySetup',
    'setup-status',
    'setup-retry',
    '受理即返回',
    'probing',
    'errorCode',
    'messageDetail',
    'errorDetail',
    '12 秒',
  ]) {
    assert.ok(section.includes(token), `contract is missing ${token}`);
  }
});
