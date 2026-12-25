/**
 * WHTEST-1307：插件「转交对话执行」（host.openChat）后的新会话发送口径。
 *
 * handoff effect 里 applyActiveId(null) 与 sendRef.current(prompt) 在同一拍执行：send 是渲染闭包，
 * 闭包里的 activeId 还是旧会话——必须读 activeIdRef（applyActiveId 同步更新的镜像），否则
 * 消息会发进旧会话，界面停在空草稿态，看起来像「进入对话未展示当前最新的会话」。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

test('WHTEST-1307: handoff auto-send opens a fresh session, not the closure-stale activeId', () => {
  const dir = path.dirname(fileURLToPath(import.meta.url));
  const webSrc = path.resolve(dir, "../src");
  const page = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');

  const sendAt = page.indexOf('const send = async (');
  assert.ok(sendAt > 0);
  const sendBody = page.slice(sendAt, page.indexOf('sendRef.current = send', sendAt));
  assert.match(sendBody, /sessionId: activeIdRef\.current/, 'send must read the mirrored ref so a same-tick applyActiveId(null) takes effect');
  assert.doesNotMatch(sendBody, /sessionId: activeId[,;]/, 'closure activeId would send the handoff prompt into the previously open session');

  const handoffAt = page.indexOf('requestedChatHandoffId');
  assert.ok(handoffAt > 0);
  assert.match(page, /suppressAutoSelectRef\.current = true;[\s\S]{0,400}?applyActiveId\(null\);[\s\S]{0,200}?sendRef\.current\(handoff\.prompt, undefined, undefined, pluginChatHandoffScope\(handoff\)\)/, 'handoff clears the selection before auto-sending');
  // 转交范围（系统会话标题 + 工具白名单）随自动发送进入新会话创建。
  assert.match(page, /\.\.\.\(handoffScope \? \{ handoff: handoffScope \} : \{\}\)/);

  const api = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.api.ts'), 'utf8');
  assert.match(api, /if \(options\?\.handoff\) body\.handoff = options\.handoff;/);
  const store = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatStreamStore.ts'), 'utf8');
  assert.match(store, /handoff\s*\?\s*handoff\.title \|\| ''/);
  assert.match(store, /autoTitle: !handoff/);
  assert.match(store, /\.\.\.\(handoff \? \{ handoff \} : \{\}\)/);
});

