import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('快捷对话设置未保存离开提示与草稿即时预览接线完整', () => {
  const pane = read('pages/settings/panes/quickchat/QuickChatPane.tsx');
  assert.match(pane, /registerLeaveGuard\(/);
  assert.match(pane, /window\.addEventListener\('beforeunload'/);
  assert.match(pane, /notifyQuickChatDraft\(\{ mode: draft\.mode, avatar: selectedAvatar \}\)/);
  assert.match(pane, /notifyQuickChatDraft\(null\)/);
  assert.match(pane, /unsavedLeaveTitle/);
  assert.match(pane, /unsavedLeaveDesc/);
  assert.match(pane, /unsavedLeaveConfirm/);

  const api = read('pages/settings/panes/quickchat/QuickChat.api.ts');
  assert.match(api, /QUICK_CHAT_DRAFT_EVENT/);
  assert.match(api, /export function notifyQuickChatDraft/);

  const widget = read('host/quickchat/QuickChatWidget.tsx');
  assert.match(widget, /QUICK_CHAT_DRAFT_EVENT/);
  assert.match(widget, /effectiveConfig/);
  assert.match(widget, /selectedAvatar: draftPreview\.avatar/);
});

test('路由层支持站内离开守卫并覆盖 navigate 与浏览器前进后退', () => {
  const router = read('router.ts');
  assert.match(router, /export function registerLeaveGuard/);
  assert.match(router, /if \(!canLeave\(next, current\)\) return;/);
  assert.match(router, /window\.addEventListener\('popstate'/);
  assert.match(router, /event\.stopImmediatePropagation\(\)/);
});
