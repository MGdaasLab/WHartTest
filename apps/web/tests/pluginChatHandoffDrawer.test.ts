/**
 * t-996：插件「转交对话执行」（host.openChat）改为右侧快捷对话抽屉承接后的行为钉住——
 * 抽屉可用时派发可取消 handoff 事件（认领则不跳页）、抽屉不可用时队列原样保留并回退旧跳页、
 * autoSend=false 只预填草稿不自动发送、队列取出即删（一次性）语义不变。
 *
 * 节点里没有 window：dispatch 用例先装一个 EventTarget 假 window（Node 自带 CustomEvent /
 * EventTarget，派发与 preventDefault 都是同步真实现），跑完摘掉；React 侧接线用源码断言钉住
 * （与 chatHandoffSend.test.ts 同一做法）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  PLUGIN_CHAT_HANDOFF_EVENT,
  dispatchPluginChatHandoffEvent,
  resolvePluginChatHandoffDelivery,
  stagePluginChatHandoff,
  takePluginChatHandoff,
  clearPluginChatHandoffs,
} from '../src/host/pluginChatHandoff.ts';

const dir = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(dir, '../src');
const leafPath = path.join(webSrc, 'host/pluginChatHandoff.ts');
const iframePath = path.join(webSrc, 'host/PluginIframe.tsx');
const widgetPath = path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx');

function installWindow(): EventTarget {
  const fakeWindow = new EventTarget();
  (globalThis as { window?: unknown }).window = fakeWindow;
  return fakeWindow;
}

function removeWindow(): void {
  Reflect.deleteProperty(globalThis, 'window');
}

test('event name matches the documented channel', () => {
  assert.equal(PLUGIN_CHAT_HANDOFF_EVENT, 'wharttest:quickchat-handoff');
});

test('dispatch: cancelable event, detail carries only handoffId, claim = preventDefault', () => {
  clearPluginChatHandoffs();
  removeWindow();
  // 没有监听方：没人认领 → false（调用方回退跳页）；队列不受影响。
  const staged = stagePluginChatHandoff({ pluginId: 'p1', prompt: '拆解需求' });
  assert.equal(dispatchPluginChatHandoffEvent(staged.id), false);
  assert.ok(takePluginChatHandoff(staged.id), 'fallback path must still find the handoff');

  const win = installWindow();
  try {
    let seenId = '';
    win.addEventListener(PLUGIN_CHAT_HANDOFF_EVENT, (event) => {
      const detail = (event as CustomEvent<{ handoffId?: unknown }>).detail;
      seenId = typeof detail?.handoffId === 'string' ? detail.handoffId : '';
      assert.equal((event as Event).cancelable, true, 'event must be cancelable so the drawer can claim it');
      (event as Event).preventDefault();
    });
    const staged2 = stagePluginChatHandoff({ pluginId: 'p1', prompt: '拆解需求' });
    assert.equal(dispatchPluginChatHandoffEvent(staged2.id), true);
    assert.equal(seenId, staged2.id);
  } finally {
    removeWindow();
    clearPluginChatHandoffs();
  }
});

test('delivery decision: drawer available → send/draft by autoSend; unavailable → fallback', () => {
  const auto = { id: 'x', pluginId: 'p', prompt: 'hi', autoSend: true };
  const draft = { id: 'y', pluginId: 'p', prompt: 'hi', autoSend: false };
  assert.equal(resolvePluginChatHandoffDelivery({ handoff: auto, drawerAvailable: true }), 'drawer-send');
  assert.equal(resolvePluginChatHandoffDelivery({ handoff: draft, drawerAvailable: true }), 'drawer-draft');
  assert.equal(resolvePluginChatHandoffDelivery({ handoff: auto, drawerAvailable: false }), 'fallback-navigate');
  assert.equal(resolvePluginChatHandoffDelivery({ handoff: null, drawerAvailable: true }), 'fallback-navigate');
});

test('drawer available: listener claims the handoff, queue consumed one-shot, replay falls back', () => {
  clearPluginChatHandoffs();
  const win = installWindow();
  try {
    const claimed: string[] = [];
    // 模拟 useQuickChatEntry 的认领顺序：取到才 preventDefault（与源码断言同序）。
    win.addEventListener(PLUGIN_CHAT_HANDOFF_EVENT, (event) => {
      const detail = (event as CustomEvent<{ handoffId?: unknown }>).detail;
      const handoff = takePluginChatHandoff(String(detail?.handoffId ?? ''));
      if (!handoff) return;
      claimed.push(handoff.id);
      (event as Event).preventDefault();
    });
    const staged = stagePluginChatHandoff({ pluginId: 'p1', prompt: '帮我拆解', autoSend: true });
    assert.equal(dispatchPluginChatHandoffEvent(staged.id), true, 'claimed by the drawer → no navigate');
    assert.deepEqual(claimed, [staged.id]);
    assert.equal(takePluginChatHandoff(staged.id), null, 'take is one-shot (取出即删)');
    assert.equal(dispatchPluginChatHandoffEvent(staged.id), false, 'replay of a consumed id falls back, no duplicate send');
  } finally {
    removeWindow();
    clearPluginChatHandoffs();
  }
});

test('drawer unavailable: no claim, queue untouched so the ChatPage fallback can consume it', () => {
  clearPluginChatHandoffs();
  const win = installWindow();
  try {
    // 模拟抽屉不可用（配置未就绪 / 无 ai.chat / 正在完整对话页）：监听方先判可用性，不取队列也不认领。
    win.addEventListener(PLUGIN_CHAT_HANDOFF_EVENT, (event) => {
      const drawerAvailable = false;
      if (!drawerAvailable) return;
      (event as Event).preventDefault();
    });
    const staged = stagePluginChatHandoff({ pluginId: 'p1', prompt: '只预填', autoSend: false });
    assert.equal(dispatchPluginChatHandoffEvent(staged.id), false);
    const taken = takePluginChatHandoff(staged.id);
    assert.ok(taken, 'queue must be intact for the /app/chat?chatHandoff=<id> fallback');
    assert.equal(taken?.autoSend, false);
    assert.equal(takePluginChatHandoff(staged.id), null);
  } finally {
    removeWindow();
    clearPluginChatHandoffs();
  }
});

test('source: openChat dispatches the claimable event and only navigates when unclaimed', () => {
  const src = fs.readFileSync(iframePath, 'utf8');
  const start = src.indexOf("if (method === 'host.openChat')");
  const end = src.indexOf("if (method === 'host.download')");
  assert.ok(start > 0 && end > start);
  const segment = src.slice(start, end);
  assert.match(segment, /const claimedByQuickChat = dispatchPluginChatHandoffEvent\(staged\.id\);/);
  assert.match(segment, /if \(!claimedByQuickChat\) \{/);
  assert.match(segment, /navigate\(`\/app\/chat\?chatHandoff=\$\{staged\.id\}`\)/);
  const dispatchAt = segment.indexOf('dispatchPluginChatHandoffEvent');
  const navigateAt = segment.indexOf('navigate(`/app/chat?chatHandoff=');
  assert.ok(dispatchAt > 0 && navigateAt > dispatchAt, 'dispatch must precede the fallback navigate');
});

test('source: handoff event is dispatched cancelable with detail.handoffId', () => {
  const src = fs.readFileSync(leafPath, 'utf8');
  const start = src.indexOf('export function dispatchPluginChatHandoffEvent');
  const end = src.indexOf('export type PluginChatHandoffDelivery');
  assert.ok(start > 0 && end > start);
  const segment = src.slice(start, end);
  assert.match(segment, /cancelable: true/);
  assert.match(segment, /detail: \{ handoffId \}/);
});

test('source: listener checks drawer availability before taking the queue, then claims or falls back', () => {
  const src = fs.readFileSync(widgetPath, 'utf8');
  const start = src.indexOf('优先由本抽屉承接');
  const end = src.indexOf('}, [enabled, config, isChatPage, openWithPrompt, openWithDraft]);');
  assert.ok(start > 0 && end > start);
  const segment = src.slice(start, end);
  assert.match(segment, /if \(!enabled\) return;/);
  assert.match(segment, /window\.addEventListener\(PLUGIN_CHAT_HANDOFF_EVENT, onHandoff\);/);
  assert.match(segment, /window\.removeEventListener\(PLUGIN_CHAT_HANDOFF_EVENT, onHandoff\);/);
  const availabilityAt = segment.indexOf('if (!config || isChatPage) return;');
  const takeAt = segment.indexOf('takePluginChatHandoff(handoffId)');
  assert.ok(availabilityAt > 0 && takeAt > availabilityAt, 'availability check must precede takePluginChatHandoff (queue stays intact for fallback)');
  assert.match(segment, /delivery === 'fallback-navigate' \|\| !handoff\) return;/);
  assert.match(segment, /event\.preventDefault\(\);/);
  assert.match(segment, /delivery === 'drawer-send'\) openWithPrompt\(handoff\.prompt, handoff\.id, handoff\.nodeId, scope\)/);
  assert.match(segment, /else openWithDraft\(handoff\.prompt, handoff\.nodeId, scope\)/);
  // 转交范围（系统会话标题 + 工具白名单）随抽屉承接一并带入新会话创建。
  assert.match(segment, /const scope = pluginChatHandoffScope\(handoff\);/);
});

test('source: autoSend=false prefills the drawer draft and never auto-sends', () => {
  const src = fs.readFileSync(widgetPath, 'utf8');
  const start = src.indexOf('的草稿预填：与自动发送同一条');
  const end = src.indexOf('const streamHasOutput');
  assert.ok(start > 0 && end > start);
  const segment = src.slice(start, end);
  assert.match(segment, /setDraft\(ctrl\.pendingDraft\)/);
  assert.match(segment, /ctrl\.consumePendingDraft\(\)/);
  assert.doesNotMatch(segment, /sendMessageRef/, 'draft prefill must not auto-send');
  // 自动发送路径（drawer-send）仍走 sendMessageRef：openWithPrompt → pendingPrompt effect。
  const sendAt = src.indexOf('const text = ctrl.pendingPrompt;');
  assert.ok(sendAt > 0);
  const sendSegment = src.slice(sendAt, src.indexOf(']);', sendAt));
  assert.match(sendSegment, /void sendMessageRef\.current\(text\)/);
});

test('source: opening with a pending draft skips the auto-focus-on-generating jump', () => {
  const src = fs.readFileSync(widgetPath, 'utf8');
  assert.match(src, /if \(ctrl\.pendingPrompt\) return;\s*if \(ctrl\.pendingDraft\) return;/);
});

test('source: handoff inherits selected nodeId synchronously into drawer & ChatPage executionTarget', () => {
  const iframe = fs.readFileSync(iframePath, 'utf8');
  assert.match(iframe, /\.\.\.\(prepared\.nodeId \? \{ nodeId: prepared\.nodeId \} : \{\}\)/);
  const widget = fs.readFileSync(widgetPath, 'utf8');
  assert.match(widget, /const inheritedNodeId = canUseNodes && ctrl\.pendingNodeId \? ctrl\.pendingNodeId : '';/);
  assert.match(widget, /applySelectedNodeId\(inheritedNodeId\);/);
  assert.match(widget, /executionTarget: selectedNodeIdRef\.current\s*\?\s*\{ mode: 'node', nodeId: selectedNodeIdRef\.current \}\s*:\s*null/);
  const chatPage = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  assert.match(chatPage, /applySelectedNodeId\(canUseNodes && handoff\.nodeId \? handoff\.nodeId : ''\);/);
  assert.match(chatPage, /executionTarget: selectedNodeIdRef\.current\s*\?\s*\{ mode: 'node', nodeId: selectedNodeIdRef\.current \}\s*:\s*null/);
});
