import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const ROOT = path.resolve(import.meta.dirname, '..');

test('ChatSubagentHeaderControl is wired into both full chat and quick chat headers', () => {
  const chatPage = fs.readFileSync(path.join(ROOT, 'src/pages/chat/ChatPage.tsx'), 'utf8');
  const quickChat = fs.readFileSync(path.join(ROOT, 'src/host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.match(chatPage, /<ChatSubagentHeaderControl\b/);
  assert.match(quickChat, /<ChatSubagentHeaderControl\b/);
});

test('ChatSubagentPanel obeys AntDesign.md component and token contracts', () => {
  const panel = fs.readFileSync(path.join(ROOT, 'src/pages/chat/ChatSubagentPanel.tsx'), 'utf8');
  const css = fs.readFileSync(path.join(ROOT, 'src/pages/chat/ChatSubagentPanel.css'), 'utf8');

  assert.match(panel, /<AppDrawer\b/);
  assert.match(panel, /<EmptyData\b/);
  assert.match(panel, /<AppIcon\b/);
  assert.doesNotMatch(panel, /<button\b/);
  assert.doesNotMatch(panel, /<dialog\b/);
  assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}|rgba?\(/);
});
