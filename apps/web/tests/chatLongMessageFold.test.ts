/**
 * 长用户消息默认折叠（插件发起 AI 生成时发给模型的长提示词不再占满整屏）。
 *
 * - 判定在零依赖叶子 chatMessageFold.ts，直接驱动；
 * - 完整对话页（ChatPage.messages）与快捷对话抽屉（QuickChatWidget.messages）同一口径，按本目录惯例做静态守卫；
 * - 复制仍是完整内容；流式输出中的消息不受影响；折叠状态按消息记在本页，刷新后仍默认收起。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  HANDOFF_PREVIEW_LINES,
  LONG_MESSAGE_CHAR_THRESHOLD,
  LONG_MESSAGE_LINE_THRESHOLD,
  LONG_MESSAGE_PREVIEW_LINES,
  countTextLines,
  isLongUserMessageText,
  isPluginHandoffMessageText,
  shouldFoldMessage,
} from '../src/pages/chat/chatMessageFold.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webRoot = path.resolve(__dirname, '..');
const read = (relPath: string): string => fs.readFileSync(path.join(webRoot, relPath), 'utf8');

test('长消息折叠：阈值落在「人手写的长消息」与「插件生成的提示词」之间', () => {
  assert.equal(LONG_MESSAGE_LINE_THRESHOLD, 12);
  assert.equal(LONG_MESSAGE_CHAR_THRESHOLD, 600);
  assert.equal(LONG_MESSAGE_PREVIEW_LINES, 6);
  // 一行约 50 个汉字：12 行 ≈ 600 字，两个阈值量级一致（行数阈值兜住多行短行，字数阈值兜住单行长文）。
  assert.ok(LONG_MESSAGE_CHAR_THRESHOLD >= LONG_MESSAGE_LINE_THRESHOLD * 40);
});

test('长消息折叠：行数按 CRLF / CR / LF 计，空消息为 0 行', () => {
  assert.equal(countTextLines(''), 0);
  assert.equal(countTextLines('一行'), 1);
  assert.equal(countTextLines('a\nb'), 2);
  assert.equal(countTextLines('a\r\nb\rc\nd'), 4);
  assert.equal(countTextLines('a\n\n\nb'), 4);
});

test('长消息折叠：普通长短的用户消息不折叠，超过 12 行或 600 字才折叠', () => {
  assert.equal(isLongUserMessageText(''), false);
  assert.equal(isLongUserMessageText('   \n  '), false);
  assert.equal(isLongUserMessageText('帮我分析这段日志里的报错原因'), false);
  // 12 行以内：不折叠（边界值）。
  const twelveLines = Array.from({ length: LONG_MESSAGE_LINE_THRESHOLD }, (_, i) => '第 ' + (i + 1) + ' 行').join('\n');
  assert.equal(isLongUserMessageText(twelveLines), false);
  // 第 13 行才折叠。
  assert.equal(isLongUserMessageText(twelveLines + '\n再多一行'), true);
  // 单行长文：600 字不折叠，601 字折叠（边界值）。
  const sixHundred = '测'.repeat(LONG_MESSAGE_CHAR_THRESHOLD);
  assert.equal(isLongUserMessageText(sixHundred), false);
  assert.equal(isLongUserMessageText(sixHundred + '试'), true);
  // 首尾空白不算内容。
  assert.equal(isLongUserMessageText('  ' + sixHundred + '  '), false);
});

test('长消息折叠：只折叠用户消息；流式输出中的消息（助手回复）不受影响', () => {
  const long = '需求\n'.repeat(40);
  assert.equal(shouldFoldMessage({ role: 'user', content: long }), true);
  assert.equal(shouldFoldMessage({ role: 'assistant', content: long }), false);
  assert.equal(shouldFoldMessage({ role: 'assistant', content: long }, true), false);
  assert.equal(shouldFoldMessage({ role: 'user', content: long }, true), false, '流式输出中的消息不折叠');
  assert.equal(shouldFoldMessage({ role: 'user', content: '继续' }), false);
  assert.equal(shouldFoldMessage({ content: long }), false, '没有角色时不折叠');
});

test('长消息折叠：完整页与快捷对话抽屉都接入同一个折叠组件，复制仍是完整内容', () => {
  const page = read('src/pages/chat/ChatPage.messages.tsx');
  assert.match(page, /import \{ ChatFoldableUserText \} from '\.\/ChatPage\.foldableText';/);
  assert.match(
    page,
    /\{message\.content \? \(\s*<ChatFoldableUserText text=\{message\.content\} bubbleClassName="msg-bubble" \/>\s*\) : null\}/,
  );
  assert.doesNotMatch(page, /<div className="msg-bubble">\{message\.content\}<\/div>/);
  // 复制按钮传的是整条消息（折叠只影响展示）。
  assert.match(page, /onCopy\(message\)/);

  const quick = read('src/host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(quick, /import \{ ChatFoldableUserText \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.foldableText';/);
  assert.match(
    quick,
    /<ChatFoldableUserText\s*text=\{msg\.content\}\s*bubbleClassName="qc-msg-bubble"\s*wrapClassName="qc-msg-fold"\s*\/>/,
  );
  assert.doesNotMatch(quick, /<div className="qc-msg-bubble">\{msg\.content\}<\/div>/);
  assert.match(quick, /onCopyMessage\(msg\)/);

  const quickCss = read('src/host/quickchat/QuickChatWidget.css');
  assert.match(quickCss, /\.qc-msg-fold \{\s*max-width: 90%;\s*\}/);
  assert.match(quickCss, /\.qc-msg-fold \.qc-msg-bubble \{\s*max-width: 100%;\s*\}/);
});

test('长消息折叠：折叠状态按消息记在组件里（默认收起），文案中英成对，展开 / 收起带无障碍语义', () => {
  const component = read('src/pages/chat/ChatPage.foldableText.tsx');
  assert.match(component, /const \[expanded, setExpanded\] = useState\(false\);/);
  assert.match(component, /const foldable = shouldFoldMessage\(\{ role: 'user', content: text \}\);/);
  assert.match(component, /zh: \{ expand: '展开', collapse: '收起' \},/);
  assert.match(component, /en: \{ expand: 'Expand', collapse: 'Collapse' \},/);
  assert.match(component, /aria-expanded=\{expanded\}/);
  assert.match(component, /aria-controls=\{textId\}/);
  assert.match(component, /onClick=\{\(\) => setExpanded\(\(prev\) => !prev\)\}/);
  // 不可折叠的普通消息没有「展开」按钮，气泡内容原样输出（不截断、不加省略）。
  assert.match(component, /\{foldable \? \(/);
  assert.match(component, /<div id=\{textId\} className=\{bubbleClassName \+ ' chat-fold-text'\}>\s*\{text\}\s*<\/div>/);
});

test('长消息折叠：样式只用现有 Token，折叠高度与露出行数一致，底部渐隐到用户气泡底色', () => {
  const css = read('src/pages/chat/ChatPage.foldableText.css');
  assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, '折叠样式不得写字面色值');
  assert.doesNotMatch(css, /--wt-|--brand-/, 'no design-package tokens');
  const folded = css.slice(
    css.indexOf('.chat-fold.is-folded .chat-fold-text {'),
    css.indexOf('}', css.indexOf('.chat-fold.is-folded .chat-fold-text {')),
  );
  // 露出的行数与叶子里的 LONG_MESSAGE_PREVIEW_LINES 同步（1lh = 气泡自己的行高；前一行是不支持 lh 的回落值）。
  assert.match(folded, new RegExp('max-height: calc\\(' + LONG_MESSAGE_PREVIEW_LINES + ' \\* 1lh\\);'));
  assert.match(folded, /overflow: hidden;/);
  assert.match(folded, /box-sizing: content-box;/);
  assert.match(css, /background: linear-gradient\(to bottom, transparent, var\(--chat-user-bg\)\);/);
  // 展开后不截断：折叠高度只挂在 is-folded 上。
  assert.doesNotMatch(css, /\.chat-fold\.is-expanded[^{]*\{[^}]*max-height/);
  assert.match(css, /\.chat-fold-toggle:focus-visible \{\s*outline: none;\s*box-shadow: 0 0 0 3px var\(--ring\);\s*\}/);
  assert.match(css, new RegExp('\\.chat-fold\\.is-folded\\.is-handoff \\.chat-fold-text \\{[\\s\\S]*max-height: calc\\(' + HANDOFF_PREVIEW_LINES + ' \\* 1lh\\);'));
});

test('长消息折叠：插件转交指令（带 REQ_HANDOFF_DATA 围栏）即使不足 12 行/600 字也默认收起', () => {
  const handoffPrompt = [
    '请调用 UI 用例生成工具 wharttest__ui_case_generate 生成 UI 自动化用例并直接入库。',
    '<<<REQ_HANDOFF_DATA',
    'kind: ui_casegen',
    'tool: wharttest__ui_case_generate',
    'environmentId: env-1',
    'nodeId: node-1',
    'headless: false',
    'goal: 一条登录用例',
    'REQ_HANDOFF_DATA>>>',
  ].join('\n');
  assert.ok(countTextLines(handoffPrompt) <= LONG_MESSAGE_LINE_THRESHOLD);
  assert.ok(handoffPrompt.length <= LONG_MESSAGE_CHAR_THRESHOLD);
  assert.equal(isPluginHandoffMessageText(handoffPrompt), true);
  assert.equal(shouldFoldMessage({ role: 'user', content: handoffPrompt }), true);
  assert.equal(shouldFoldMessage({ role: 'assistant', content: handoffPrompt }), false);
  // 只有半边围栏不算完整转交消息，不误折叠普通对话
  assert.equal(isPluginHandoffMessageText('提到 <<<REQ_HANDOFF_DATA 标记'), false);
});
