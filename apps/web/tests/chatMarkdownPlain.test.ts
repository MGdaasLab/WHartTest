/**
 * 最终回复的 Markdown 展示回归：代码块（含 JSON）一律按普通 Markdown 完整渲染，
 * 不再对复访的 JSON 代码块做自动收起 / 展开，也不保留折叠开关样式。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

test('ChatMarkdown 不再有 JSON 复访折叠：代码块始终完整渲染', () => {
  const md = read('pages/chat/ChatMarkdown.tsx');
  assert.doesNotMatch(md, /chatMarkdownCode|collapseJsonOnRevisit|isJsonCodeBlock|initialCodeBlockOpen/);
  assert.doesNotMatch(md, /chat-md-pre-toggle|chat-md-pre-chevron|chat-md-pre-meta|is-collapsed/);
  assert.match(md, /function CodeBlock\(\{ lang, code \}: \{ lang: string; code: string \}\)/);
  assert.match(md, /<span>\{lang \|\| 'code'\}<\/span>/, '保留语言标签（缺省 code）');
  assert.match(
    md,
    /<pre className="chat-md-pre">\s*<code>\{code\}<\/code>\s*<\/pre>/,
    '代码块直接渲染全文',
  );
  assert.match(md, /className="chat-md-copy"/, '保留一键复制');
  assert.equal(
    fs.existsSync(path.join(webSrc, 'pages/chat/chatMarkdownCode.ts')),
    false,
    '旧的 JSON 折叠判定模块已移除',
  );
});

test('完整对话页与快捷对话抽屉的最终回复都只传 content + streaming', () => {
  for (const rel of ['pages/chat/ChatPage.messages.tsx', 'host/quickchat/QuickChatWidget.messages.tsx']) {
    const src = read(rel);
    assert.doesNotMatch(src, /collapseJsonOnRevisit/, rel + ' 不再启用 JSON 自动折叠');
    assert.match(src, /<ChatMarkdown content=\{(?:message|msg)\.content\} streaming=\{streaming\} \/>/);
  }
});

test('聊天样式不再残留 JSON 折叠开关相关规则', () => {
  for (const rel of ['pages/chat/ChatPage.messages.css', 'host/quickchat/QuickChatWidget.css']) {
    const css = read(rel);
    assert.doesNotMatch(css, /chat-md-pre-toggle|chat-md-pre-chevron|chat-md-pre-meta|\.is-collapsed/);
    assert.match(css, /\.chat-md-pre-head \{/);
    assert.match(css, /\.chat-md-copy \{/);
  }
});
