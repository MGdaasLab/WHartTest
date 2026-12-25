import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const readText = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('WHTEST-856/849: 压缩按钮只由压缩动作自己的状态驱动，不复用全局 busy', () => {
  const actions = readText('pages/chat/ChatPage.actions.ts');
  const panel = readText('pages/chat/ChatPage.context.tsx');
  const page = readText('pages/chat/ChatPage.tsx');

  // 原缺陷：compressHistory 只置全局 busy，右栏压缩按钮 disabled={busy}——片段开关 / 自动裁剪 /
  // 记忆抽取等共用 busy 的动作进行时，压缩按钮被误禁用（旧版悬浮卡还误显示「压缩中…」）。
  // 修复：compressHistory 维护独立的 compressing 状态（进入置位、finally 复位），经 hook 返回。
  assert.match(actions, /const \[compressing, setCompressing\] = useState\(false\)/);
  const compressFn = actions.slice(actions.indexOf('const compressHistory'), actions.indexOf('const saveMemory'));
  assert.ok(compressFn.length > 0);
  assert.match(compressFn, /setCompressing\(true\)/);
  assert.match(compressFn, /finally \{\s*setCompressing\(false\);\s*setBusy\(false\);\s*\}/);
  assert.match(actions, /return \{[\s\S]*?compressing,[\s\S]*?\};/);

  // 页面把独立状态传给右栏（而不是 busy）。
  assert.match(page, /compressing=\{compressing\}/);

  // 压缩按钮的禁用与文案只看 compressing / historyCompressed：busy 不再参与。
  const btnStart = panel.indexOf('ctx-compact-btn');
  assert.ok(btnStart > 0);
  const btnBlock = panel.slice(btnStart, panel.indexOf('</button>', btnStart));
  assert.match(btnBlock, /disabled=\{compressing \|\| context\.historyCompressed\}/);
  assert.doesNotMatch(btnBlock, /\bbusy\b/);
  // 「压缩中… / Compacting…」只在真正压缩（compressing）时出现；已压缩分支文案不变。
  assert.match(btnBlock, /\{compressing\s*\? isEn\s*\? 'Compacting…'\s*: '压缩中…'/);
  assert.match(btnBlock, /'Compacted'/);
  assert.match(btnBlock, /'已压缩'/);

  // 其它控件仍按全局 busy 串行（修复不放大并发改动面）：片段开关等保持 disabled={busy}。
  assert.match(panel, /disabled=\{busy\}/);
});

test('WHTEST-856/849: 发送环悬浮卡保持只读——压缩入口只在右栏，悬浮卡无压缩按钮与「压缩中」文案', () => {
  const ring = readText('pages/chat/ChatSendWithContextRing.tsx');
  // 悬浮卡是 role="tooltip" 的只读明细：没有压缩按钮、没有压缩中文案、不接压缩回调。
  assert.match(ring, /role="tooltip"/);
  assert.doesNotMatch(ring, /chat-ctx-hovercard-compress/);
  assert.doesNotMatch(ring, /压缩中/);
  assert.doesNotMatch(ring, /onCompress/);
});
