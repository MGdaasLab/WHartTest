/**
 * 消息外观收口：AI 回复不套气泡窗（直接铺在背景上，用户气泡保留），
 * 消息脚标的复制按钮改为紧凑的图标按钮（带复制成功变勾反馈）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

function ruleFor(css: string, selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = new RegExp(`${escaped} \\{[\\s\\S]*?\\n\\}`).exec(css);
  assert.ok(match, 'css rule must exist: ' + selector);
  return match[0];
}

test('完整对话页：AI 回复无气泡窗，用户气泡样式保留', () => {
  const css = read('pages/chat/ChatPage.messages.css');
  const aiBubble = ruleFor(css, '.page-chat .msg:not(.msg--user) > .msg-body > .msg-bubble:not(.chat-typing)');
  assert.match(aiBubble, /padding:\s*0;/);
  assert.match(aiBubble, /border:\s*0;/);
  assert.match(aiBubble, /border-radius:\s*0;/);
  assert.match(aiBubble, /background:\s*transparent;/);
  assert.match(aiBubble, /box-shadow:\s*none;/);
  const userBubble = ruleFor(css, '.page-chat .msg--user .msg-bubble');
  assert.match(userBubble, /box-shadow:\s*var\(--apple-shadow-sm\);/);
  assert.doesNotMatch(userBubble, /background:\s*transparent/);
});

test('快捷对话抽屉：AI 回复同样无气泡窗，用户气泡保留', () => {
  const css = read('host/quickchat/QuickChatWidget.css');
  const aiBubble = ruleFor(css, '.qc-msg--assistant .qc-msg-bubble:not(.qc-msg-typing)');
  assert.match(aiBubble, /padding:\s*0;/);
  assert.match(aiBubble, /border:\s*0;/);
  assert.match(aiBubble, /border-radius:\s*0;/);
  assert.match(aiBubble, /background:\s*transparent;/);
  assert.match(aiBubble, /box-shadow:\s*none;/);
  const userBubble = ruleFor(css, '.qc-msg--user .qc-msg-bubble');
  assert.match(userBubble, /background:\s*var\(--chat-user-bg\);/);
});

test('消息脚标复制按钮在两处消息区都改为小图标按钮', () => {
  const page = read('pages/chat/ChatPage.messages.tsx');
  assert.match(page, /import \{ Copy \} from 'lucide-react';/);
  assert.match(page, /import \{ AppCheckMark, AppIcon \} from '\.\.\/\.\.\/components';/);
  assert.match(
    page,
    /icon=\{copied \? <AppCheckMark \/> : <AppIcon icon=\{Copy\} size=\{14\} \/>\}/,
    '完整对话页复制按钮为图标按钮（复制成功短暂变勾）',
  );
  assert.match(page, /copyMessage: '复制消息'/);
  assert.match(page, /copyMessage: 'Copy message'/);
  assert.match(page, /copiedMessage: '已复制消息'/);
  assert.match(page, /copiedMessage: 'Copied'/);
  // 按钮不再输出可见文字「复制」。
  const copyButtonStart = page.indexOf('className="chat-copy"');
  assert.ok(copyButtonStart >= 0, '复制按钮仍挂 chat-copy 类');
  const copyButton = page.slice(copyButtonStart, copyButtonStart + 520);
  assert.doesNotMatch(copyButton, />\s*复制\s*</);
  assert.match(copyButton, /onClick=\{handleCopyClick\}/);
  assert.match(page, /onCopy\(message\)/);

  const quick = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(quick, /import \{ Copy \} from 'lucide-react';/);
  assert.match(quick, /import \{ AppCheckMark, AppIcon \} from '\.\.\/\.\.\/components';/);
  const quickStart = quick.indexOf('className="qc-msg-copy"');
  assert.ok(quickStart >= 0, '快捷对话复制按钮仍挂 qc-msg-copy 类');
  const quickCopyButton = quick.slice(quickStart, quickStart + 520);
  assert.match(
    quickCopyButton,
    /icon=\{copiedMsgId === msg\.id \? <AppCheckMark \/> : <AppIcon icon=\{Copy\} size=\{14\} \/>\}/,
  );
  assert.match(quickCopyButton, /title=\{copiedMsgId === msg\.id \? t\.copied : t\.copy\}/);
  assert.doesNotMatch(quickCopyButton, />\s*\{copiedMsgId/);
  assert.match(quick, /onCopyMessage\(msg\)/);
});

test('小图标复制按钮样式只用主题 Token 且紧凑', () => {
  const pageCss = read('pages/chat/ChatPage.messages.css');
  const pageCopy = ruleFor(pageCss, '.page-chat .chat-copy.ant-btn');
  assert.match(pageCopy, /width:\s*24px;/);
  assert.match(pageCopy, /height:\s*24px;/);
  assert.match(pageCopy, /color:\s*var\(--text-4\);/);
  const quickCss = read('host/quickchat/QuickChatWidget.css');
  const quickCopy = ruleFor(quickCss, '.qc-popover .qc-msg-copy.ant-btn');
  assert.match(quickCopy, /width:\s*24px;/);
  assert.match(quickCopy, /height:\s*24px;/);
  assert.match(quickCopy, /color:\s*var\(--text-4\);/);
  for (const css of [pageCopy, quickCopy]) {
    assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);
  }
});
