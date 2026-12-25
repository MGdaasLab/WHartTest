import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const dir = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(dir, '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('WHTEST-1441: quick chat new-session button works while a conversation is streaming', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const buttonBlock = /<button[^>]*aria-label=\{t\.newChat\}[\s\S]*?onClick=\{startNewSession\}/.exec(widget);
  assert.ok(buttonBlock, 'header new-chat button wires aria-label + startNewSession');
  assert.doesNotMatch(buttonBlock[0], /disabled=\{sending\}/);

  const fnBlock = /const startNewSession = \(\) => \{[\s\S]*?\n  \};/.exec(widget);
  assert.ok(fnBlock, 'startNewSession function found');
  assert.doesNotMatch(fnBlock[0], /if \(sending\) return;/);
  assert.match(fnBlock[0], /setCurrentSessionId\(null\)/);
});

test('WHTEST-1441: full chat page new-session stays available during streaming', () => {
  const sidebar = read('pages/chat/ChatPage.sessions.tsx');
  assert.match(sidebar, /onClick=\{onCreate\} disabled=\{creating\}/);
  assert.doesNotMatch(sidebar, /onClick=\{onCreate\} disabled=\{sending\}/);

  const page = read('pages/chat/ChatPage.tsx');
  const createFn = /const createSession = async \(\) => \{[\s\S]*?\n  \};/.exec(page);
  assert.ok(createFn, 'createSession function found');
  assert.doesNotMatch(createFn[0], /sending/);
});
