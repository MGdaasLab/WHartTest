/**
 * `host.ai.complete` / `host.ai.cancel`（插件页面经 T2 桥接调用默认对话模型）的回归。
 *
 * 宿主把模型调用包成流式 HTTP；插件需要能在「AI 对话」里被停止后收口自己的生成任务，
 * 所以这里钉住三件事：停止码能从 INTERNAL_ERROR 还原回插件、callId 只接受安全字符、
 * `host.ai.cancel` 与 complete 共用同一套 apiAllowlist 授权语义。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { isT2MethodAllowed } from '../../../packages/ui-plugin-sdk/src/iframe-bridge.ts';
import {
  PLUGIN_AI_CALL_ID_MAX_CHARS,
  PLUGIN_AI_CANCEL_ID_LIMIT,
  PLUGIN_AI_ERROR_CODES,
  PLUGIN_AI_IDLE_TIMEOUT_MS,
  isPluginAiErrorCode,
  normalizePluginAiCallId,
  restorePluginAiErrorCode,
} from '../src/host/pluginAiBridge.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const repoRoot = path.resolve(__dirname, '../../..');

test('停止码只放行白名单：插件 AI 调用被用户停止时不能退化成 INTERNAL_ERROR', () => {
  for (const code of PLUGIN_AI_ERROR_CODES) {
    const reply = restorePluginAiErrorCode(
      { ok: false, error: { code: 'INTERNAL_ERROR', message: 'x' } },
      { code },
    );
    assert.equal(reply?.error?.code, code);
    assert.equal(isPluginAiErrorCode(code), true);
  }

  // 成功应答、空 failure、未知码都不改写。
  const okReply = { ok: true };
  assert.equal(restorePluginAiErrorCode(okReply, { code: 'plugin_ai_stopped' }), okReply);
  const untouched = { ok: false, error: { code: 'INTERNAL_ERROR', message: 'x' } };
  assert.deepEqual(restorePluginAiErrorCode(untouched, {}), untouched);
  assert.deepEqual(
    restorePluginAiErrorCode(untouched, { code: 'plugin_ai_unknown' as never }),
    untouched,
  );
  assert.equal(restorePluginAiErrorCode(null, { code: 'plugin_ai_stopped' }), null);
});

test('callId 只接受安全字符且限长：非法值按未提供处理', () => {
  assert.ok(PLUGIN_AI_CANCEL_ID_LIMIT >= 12, '取消列表上限不能低于插件默认并发 12');
  assert.equal(normalizePluginAiCallId('ai-1-k3j4h5'), 'ai-1-k3j4h5');
  assert.equal(normalizePluginAiCallId('  ai_2  '), 'ai_2');
  assert.equal(normalizePluginAiCallId(''), '');
  assert.equal(normalizePluginAiCallId(undefined), '');
  assert.equal(normalizePluginAiCallId(17), '');
  assert.equal(normalizePluginAiCallId('a'.repeat(PLUGIN_AI_CALL_ID_MAX_CHARS)), 'a'.repeat(PLUGIN_AI_CALL_ID_MAX_CHARS));
  assert.equal(normalizePluginAiCallId('a'.repeat(PLUGIN_AI_CALL_ID_MAX_CHARS + 1)), '');
  for (const bad of ['a b', 'a/b', 'a.b', 'a*b', 'a\nb', 'a\u0000b']) {
    assert.equal(normalizePluginAiCallId(bad), '', bad);
  }
});

test('host.ai.cancel 与 host.ai.complete 共用授权：精确声明或 ai:write / host:ai', () => {
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['host.ai.cancel']), true);
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['ai:write']), true);
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['host:ai']), true);
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['host:write']), true);
  // 只有精确名才能授权时，host:read / 别的域不隐含。
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['host:read']), false);
  assert.equal(isT2MethodAllowed('host.ai.cancel', ['plugin:write']), false);

  // 插件的取消路径必须真的登记在桥的处理器与 ChatStreamStore 的外部停止登记上。
  const iframe = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  assert.match(iframe, /method === 'host\.ai\.cancel'/);
  assert.match(iframe, /entry\.callState\.reason = 'cancelled';/);
  assert.match(iframe, /callState\.reason = 'stopped';/);
  assert.match(iframe, /beginExternalStream\([\s\S]{0,600}?controller\.abort\(\)/);

  const store = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatStreamStore.ts'), 'utf8');
  assert.match(store, /private externalStops = new ChatExternalStopRegistry\(\)/);
  assert.match(store, /this\.externalStops\.register\(sessionId, stop\.callId, stop\.onStop\)/);
  assert.match(store, /const hadExternal = this\.externalStops\.stopSession\(sessionId\);/);
  assert.match(store, /void this\.alignStoppedDetail\(sessionId\);/);
});

test('模型流有静默看门狗：插件 RPC 超时后宿主也会断开 HTTP 流', () => {
  assert.ok(PLUGIN_AI_IDLE_TIMEOUT_MS > 0);
  const iframe = fs.readFileSync(path.join(webSrc, 'host/PluginIframe.tsx'), 'utf8');
  assert.match(iframe, /PLUGIN_AI_IDLE_TIMEOUT_MS/);
  assert.match(iframe, /callState\.reason = 'timeout';/);
  assert.match(iframe, /plugin_ai_timeout/);
  // WHTEST-1239：超时按错误态收尾，不能冒充用户「已停止」。
  assert.match(
    iframe,
    /callState\.reason === 'timeout' \? '模型调用超时（长时间没有响应）。' : null/,
  );
  assert.match(
    iframe,
    /callState\.reason === 'stopped' \|\| callState\.reason === 'cancelled'/,
  );

  const bridge = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/public/bridge.js'),
    'utf8',
  );
  assert.match(bridge, /err\.code === 'timeout'[\s\S]{0,300}?cancelAiCalls\(\[callId\]\)/);
});

test('取消生成只停本轮生成池的调用，不误伤同页 AI 优化（WHTEST-1246）', () => {
  const bridge = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/public/bridge.js'),
    'utf8',
  );
  // 显式数组（哪怕是空数组）只取消列出的 callId；不传才是本页全部。
  assert.match(bridge, /const explicit = Array\.isArray\(callIds\);/);
  assert.match(bridge, /explicit \? \{ callIds: ids \}/);

  // React 版生成不再发 host.ai.cancel：生成取消收口到服务端任务；AI 优化仍是独立的
  // host.ai.complete 单调用，只依赖桥的本地超时取消，不共享生成任务池。
  const generate = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/src/components/AiGenerate.tsx'),
    'utf8',
  );
  assert.match(generate, /write\('ai\/job-cancel', \{\}\)/);
  assert.doesNotMatch(generate, /cancelAiCalls|aiComplete/);

  const improve = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/src/components/AiImprove.tsx'),
    'utf8',
  );
  assert.match(improve, /aiComplete\(\{/);
  assert.doesNotMatch(improve, /ai\/job-cancel|cancelGenerate/);

  const api = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/src/api.ts'),
    'utf8',
  );
  assert.match(api, /getBridge\(\)\.cancelAiCalls\(callIds\)/);
});

test('AI 生成的工具写入按任务只转发一次 caseChanges（WHTEST-1246）', () => {
  const generate = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/src/components/AiGenerate.tsx'),
    'utf8',
  );
  assert.match(generate, /const settledJobIdRef = useRef\(''\);/);
  assert.match(generate, /settledJobIdRef\.current === view\.id/);
  assert.match(generate, /settledJobIdRef\.current = view\.id/);
  assert.match(generate, /notifyCaseChanges\(view\.caseChanges\)/);

  const type = fs.readFileSync(
    path.join(repoRoot, 'bundled-plugins/test-cases/frontend/src/types.ts'),
    'utf8',
  );
  assert.match(type, /caseChanges\?: unknown\[\];/);
  assert.match(type, /applyError\?: string;/);
});
