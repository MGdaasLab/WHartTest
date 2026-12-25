import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  STOP_DETAIL_MAX_CHARS,
  resolveStopReasonText,
  sanitizeStopDetail,
  type StopReasonLabels,
} from '../src/lib/chatStopReason.ts';

/**
 * 对话自动停止原因（步数到顶 / 模型中途出错 / 超时）：
 * 1. 叶子模块的行为：detail 清洗与文案解析（含非法 detail）；
 * 2. 文本守卫：聊天页与快捷对话浮窗都接入了原因文案，且中英文案成对。
 */

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string) => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

/** 记录入参的文案表：既验证「带没带 detail」，也验证最终文案取自对应的原因。 */
function recordingLabels(): StopReasonLabels & { calls: [string, string][] } {
  const calls: [string, string][] = [];
  const record =
    (name: string) =>
    (value: string): string => {
      calls.push([name, value]);
      return name + (value ? '<' + value + '>' : '');
    };
  return {
    calls,
    max_iters: record('max_iters'),
    timeout: record('timeout'),
    error: record('error'),
  };
}

test('sanitizeStopDetail: 去控制字符、压空白、去首尾空白', () => {
  assert.equal(sanitizeStopDetail(null), '');
  assert.equal(sanitizeStopDetail(undefined), '');
  // 数值原样转文本；对象等结构化值不做隐式转换（不会抛错、不会带出 [object Object]）。
  assert.equal(sanitizeStopDetail(900), '900');
  assert.equal(sanitizeStopDetail({ toString: null }), '');
  assert.equal(sanitizeStopDetail(['a', 'b']), '');

  assert.equal(sanitizeStopDetail('  upstream 503\n\t please   retry  '), 'upstream 503 please retry');
  // 行分隔符 / 不换行空格 / 全角空格都属于空白，压成单个空格，不会另起一行。
  assert.equal(sanitizeStopDetail('a\u2028b\u00a0c\u3000d'), 'a b c d');
  // C0 / C1 控制字符、Bidi 控制与零宽字符直接剔除。
  assert.equal(sanitizeStopDetail('a\u0000b\u000bc\u007fd\u009be'), 'abcde');
  assert.equal(sanitizeStopDetail('a\u200bb\u202ec\u2060d\ufeffe'), 'abcde');
  assert.equal(sanitizeStopDetail('   '), '');
});

test('sanitizeStopDetail: 默认截断到 200 字符且不切开代理对', () => {
  assert.equal(STOP_DETAIL_MAX_CHARS, 200);
  assert.equal(sanitizeStopDetail('x'.repeat(450)), 'x'.repeat(200));
  // 200 个表情各占 2 个 UTF-16 码元：按字符截断，不会留下半个代理对。
  const emoji = '😀';
  assert.equal(sanitizeStopDetail(emoji.repeat(250)), emoji.repeat(200));
  assert.equal(sanitizeStopDetail('abcdef', 3), 'abc');
  assert.equal(sanitizeStopDetail('abcdef', 0), '');
  assert.equal(sanitizeStopDetail('abcdef', 10), 'abcdef');
  // 非法的 max 回落默认值。
  assert.equal(sanitizeStopDetail('x'.repeat(250), -1), 'x'.repeat(200));
  assert.equal(sanitizeStopDetail('x'.repeat(250), Number.NaN), 'x'.repeat(200));
});

test('resolveStopReasonText: 步数 / 时限只在 detail 是 1–6 位数字时带入文案', () => {
  const labels = recordingLabels();

  labels.calls.length = 0;
  assert.equal(resolveStopReasonText('max_iters', '80', labels), 'max_iters<80>');
  assert.deepEqual(labels.calls, [['max_iters', '80']]);
  assert.equal(resolveStopReasonText('max_iters', ' 12 ', labels), 'max_iters<12>');
  // 4–6 位带入：步数上限 100000、时长兜底可配到 86400 秒，都在 6 位以内。
  for (const good of ['1000', '86400', '100000']) {
    assert.equal(
      resolveStopReasonText('max_iters', good, labels),
      'max_iters<' + good + '>',
      'max_iters detail=' + good,
    );
    assert.equal(
      resolveStopReasonText('timeout', good, labels),
      'timeout<' + good + '>',
      'timeout detail=' + good,
    );
  }
  // 7 位起超出合法上限，不带入（文案省略括号）。
  for (const bad of ['', 'abc', '80 步', '1234567', '0x10', '8.5', '-1', '1e2', undefined, null]) {
    assert.equal(resolveStopReasonText('max_iters', bad, labels), 'max_iters', 'max_iters detail=' + String(bad));
    assert.equal(resolveStopReasonText('timeout', bad, labels), 'timeout', 'timeout detail=' + String(bad));
  }

  labels.calls.length = 0;
  assert.equal(resolveStopReasonText('timeout', '900', labels), 'timeout<900>');
  assert.deepEqual(labels.calls, [['timeout', '900']]);
  assert.equal(resolveStopReasonText('timeout', '5', labels), 'timeout<5>');
});

test('resolveStopReasonText: 模型出错的 detail 清洗后带入，空 detail 传空串', () => {
  const labels = recordingLabels();
  assert.equal(resolveStopReasonText('error', '  upstream 503\n please   retry ', labels), 'error<upstream 503 please retry>');
  assert.equal(resolveStopReasonText('error', '\u0000boom\u202e', labels), 'error<boom>');
  assert.equal(resolveStopReasonText('error', 'x'.repeat(300), labels), 'error<' + 'x'.repeat(200) + '>');
  assert.equal(resolveStopReasonText('error', undefined, labels), 'error');
  assert.equal(resolveStopReasonText('error', null, labels), 'error');
  assert.equal(resolveStopReasonText('error', { code: 503 }, labels), 'error');
});

test('resolveStopReasonText: 未知原因 / 空原因返回 null，不调用任何文案', () => {
  const labels = recordingLabels();
  for (const reason of ['paused', 'MAX_ITERS', 'max_iters ', '', null, undefined]) {
    assert.equal(resolveStopReasonText(reason, '80', labels), null, 'reason=' + String(reason));
  }
  assert.deepEqual(labels.calls, []);
});

// ---------------------------------------------------------------------------
// 文本守卫：两处界面都接入原因文案，中英文案成对
// ---------------------------------------------------------------------------
const ZH_COPY = [
  '已达本轮最大步数',
  '发送「继续」可接着做',
  '系统管理 → 模型配置',
  '每轮最大步数',
  '本轮超过最长执行时限',
  '本轮因模型调用出错而中断：',
  '本轮因模型调用出错而中断。',
];
const EN_COPY = [
  'Reached the step limit for this turn',
  'Send "Continue" to pick up where it left off',
  'Max steps per turn',
  'System → Model Config',
  'This turn exceeded the time limit',
  'This turn was interrupted by a model error: ',
  'This turn was interrupted by a model error.',
];

/** 把文案表源码切出 zh / en 两段：从给定起点到下一段语言块（或结尾）之间。 */
function splitLanguageBlocks(source: string, startMarker: string): { zh: string; en: string } {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, 'copy table must exist: ' + startMarker);
  const table = source.slice(start);
  const enIndex = table.indexOf('  en: {');
  assert.ok(enIndex > 0, 'copy table must keep separate zh and en blocks (zh first, en after)');
  return { zh: table.slice(0, enIndex), en: table.slice(enIndex) };
}

function assertCopyPair(source: string, startMarker: string, label: string) {
  const { zh, en } = splitLanguageBlocks(source, startMarker);
  for (const text of ZH_COPY) assert.ok(zh.includes(text), label + ' zh copy missing: ' + text);
  for (const text of EN_COPY) assert.ok(en.includes(text), label + ' en copy missing: ' + text);
  // 中文段不得混入英文文案，英文段不得混入中文文案（成对维护，不是只补了一种语言）。
  for (const text of EN_COPY) assert.ok(!zh.includes(text), label + ' zh block must not contain en copy: ' + text);
  for (const text of ZH_COPY) assert.ok(!en.includes(text), label + ' en block must not contain zh copy: ' + text);
  // N 为空时省略括号：步数 / 秒数都走同一个条件表达式。
  for (const block of [zh, en]) {
    assert.match(block, /max_iters: \(n\) =>/);
    assert.match(block, /timeout: \(n\) =>/);
    assert.match(block, /error: \(detail\) =>/);
    assert.match(block, /n \? [^\n]*\$\{n\}[^\n]*: ''/);
  }
}

test('聊天页消息流接入停止原因文案：解析得出时显示原因，否则维持「对话已暂停」', () => {
  const msg = read('pages/chat/ChatPage.messages.tsx');
  assert.match(msg, /import \{ resolveStopReasonText, type StopReasonLabels \} from '\.\.\/\.\.\/lib\/chatStopReason';/);
  assert.match(msg, /resolveStopReasonText\(message\.stopReason, message\.stopDetail, labels\.stopReason\)/);
  // 原有守卫文本原样保留（apps/web/tests/chatUiFixes.test.ts 依赖）。
  assert.match(msg, /const isStopped = message\.status === 'stopped' \|\| message\.tag === '已停止';/);
  assert.match(msg, /className="chat-paused-note"/);
  assert.match(msg, /paused: '对话已暂停'/);
  assert.match(msg, /paused: 'Conversation paused'/);
  // 原因能解析时显示原因文案，解析不出时回落默认的暂停提示。
  assert.match(msg, /\{stopReasonText \?\? labels\.paused\}/);
  assert.match(msg, /data-stop-reason=\{stopReasonText \? message\.stopReason : undefined\}/);
  assertCopyPair(msg, 'const MESSAGE_TEXT', 'ChatPage.messages');
});

test('聊天消息类型带上 stopReason / stopDetail', () => {
  const types = read('pages/chat/ChatPage.types.ts');
  assert.match(types, /  stopReason\?: string;/);
  assert.match(types, /  stopDetail\?: string;/);
});

test('快捷对话浮窗：气泡下方同样显示原因，文案表补齐中英文', () => {
  const messages = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(messages, /import \{ resolveStopReasonText \} from '\.\.\/\.\.\/lib\/chatStopReason';/);
  assert.match(messages, /resolveStopReasonText\(msg\.stopReason, msg\.stopDetail, t\.stopReason\)/);
  // 仅在 stopReason 能解析时渲染这一行。
  assert.match(messages, /\{stopReasonText \? \(\s*<div className="qc-msg-stop" data-stop-reason=\{msg\.stopReason\}>/);

  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  assert.match(copy, /import type \{ StopReasonLabels \} from '\.\.\/\.\.\/lib\/chatStopReason';/);
  assert.match(copy, /  stopReason: StopReasonLabels;/);
  assertCopyPair(copy, 'export const COPY', 'QuickChatWidget.copy');
});
