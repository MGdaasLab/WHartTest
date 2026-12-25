import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const chat = path.resolve(__dirname, '../src/pages/chat');
const read = (f) => fs.readFileSync(path.join(chat, f), 'utf8');

test('WHTEST-1141 chat avatar matches top-right: UserAvatar role parity, no size/bg override', () => {
  const msg = read('ChatPage.messages.tsx');
  assert.match(msg, /currentUser\?\.role === 'admin'/);
  assert.match(msg, /currentUser\?\.roleName \|\| currentUser\?\.role/);
  assert.match(msg, /role=\{roleLabel\}/);
  assert.match(msg, /className="msg-avatar--user-photo"/);
  assert.doesNotMatch(msg, /className="msg-avatar msg-avatar--user-photo"/);
  const css = read('ChatPage.messages.css');
  const avatarBlock = /\.page-chat \.msg--user \.msg-avatar--user-photo \{[\s\S]*?\n\}/.exec(css)[0];
  assert.doesNotMatch(avatarBlock, /inline-size:\s*35px/);
  assert.doesNotMatch(avatarBlock, /background:\s*var\(--surface-soft\)/);
});

test('WHTEST-1140 visible right scrollbar rides the global scrollbar contract', () => {
  const css = read('ChatPage.messages.css');
  const scrollBlock = /\.page-chat \.chat-scroll \{[\s\S]*?\n\}/.exec(css)[0];
  // b407fc43 起滚动条由 _theme.scss 全局契约统一提供（WHTEST-1140 的可见滚动条诉求收敛到全局）：
  // 元素一旦写入标准 scrollbar-width / scrollbar-color 就会禁用 Chromium 的轴级 WebKit 伪元素，
  // 因此对话列表必须保持无局部滚动条声明，只保留 overflow-y 滚动容器语义。
  assert.match(scrollBlock, /overflow-y:\s*auto/);
  assert.doesNotMatch(scrollBlock, /scrollbar-(width|color):/);
  assert.doesNotMatch(css, /\.page-chat \.chat-scroll::-webkit-scrollbar/);

  const theme = fs.readFileSync(path.join(chat, '../../styles/_theme.scss'), 'utf8');
  // Firefox：仅 Firefox 命中的 @supports 内统一 thin + 主题色滑条。
  const firefoxBlock =
    /@supports \(-moz-appearance: none\) and \(not selector\(::-webkit-scrollbar\)\)\s*\{[\s\S]*?\n\}/.exec(
      theme,
    )[0];
  assert.match(firefoxBlock, /scrollbar-width:\s*thin/);
  assert.match(firefoxBlock, /scrollbar-color:\s*var\(--scrollbar-thumb\) transparent/);
  // Chromium：全局轴级伪元素给所有滚动容器 6px 可见滑条，悬停 / 拖动加深。
  assert.match(theme, /::-webkit-scrollbar \{\s*width:\s*6px;\s*height:\s*6px;/);
  assert.match(theme, /::-webkit-scrollbar-thumb \{[\s\S]*?background-color:\s*var\(--scrollbar-thumb\)/);
  assert.match(theme, /::-webkit-scrollbar-thumb:active \{\s*background-color:\s*var\(--scrollbar-thumb-active\);/);
});

test('WHTEST-1139 system session hides English requirement subtitle', () => {
  const page = read('ChatPage.tsx');
  assert.match(page, /headIsSystem = headSession\?\.kind === 'system' \|\| headSession\?\.origin === 'system'/);
  assert.match(page, /headIsMain \|\| headIsSystem \? '' :/);
});

test('WHTEST-1142 paused notice bilingual, no empty bubble, no stream cursor', () => {
  const msg = read('ChatPage.messages.tsx');
  assert.match(msg, /paused: '对话已暂停'/);
  assert.match(msg, /paused: 'Conversation paused'/);
  assert.match(msg, /resume: '继续生成'/);
  assert.match(msg, /resume: 'Continue generating'/);
  assert.match(msg, /const isStopped = message\.status === 'stopped' \|\| message\.tag === '已停止'/);
  assert.match(msg, /className="chat-paused-note"/);
  assert.match(msg, /!message\.content && \(message\.thinking \|\| isStopped\) \? null/);
  // 流式判定收口在共享的 isMessageStreaming（WHTEST-2645）：stopped 立即退场，快捷对话同口径。
  assert.match(msg, /isMessageStreaming\(streamingMessage, message\.id\)/);
  const css = read('ChatPage.messages.css');
  assert.match(css, /\.page-chat \.chat-paused-note \{/);
  // 首轮输出前停止：无正文的 stopped 流式消息也要并入列表，提示才有挂载点。
  // 判定收在 chatMessageList 的 shouldMergeStreamingMessage（WHTEST-1226：完整对话页与快捷对话共用一份）。
  assert.match(msg, /shouldMergeStreamingMessage\(streamingMessage\) \? streamingMessage : null/);
  const list = read('chatMessageList.ts');
  assert.match(list, /return hasStreamOutput\(streamingMessage\) \|\| streamingMessage\?\.status === 'stopped';/);
});

test('WHTEST-1142 stop before first token keeps a local stopped placeholder and survives align fallback', () => {
  const store = read('ChatStreamStore.ts');
  // 停止落定：没有 streamingMessage（尚未收到 onStart）时补本地占位。
  // 合入口径（WHTEST-1226）：占位收在 createLocalStoppedReply()（带停止时刻），id 常量 STOPPED_LOCAL_ID。
  assert.match(store, /const STOPPED_LOCAL_ID = 'stopped-local'/);
  assert.match(
    store,
    /function createLocalStoppedReply\(\): ChatMessage \{\s*return \{ id: STOPPED_LOCAL_ID, role: 'assistant', time: nowTime\(\), content: '', status: 'stopped', tag: STOPPED_TAG \};/,
  );
  assert.match(store, /: createLocalStoppedReply\(\),\s*\}\)\);\s*await this\.alignStoppedDetail\(targetId\);/);
  // 对齐兜底：服务端没落盘「已停止」消息时保留本地 stopped 消息，提示不闪失。
  assert.match(
    store,
    /streamingMessage:\s*\n\s*state\.streamingMessage\?\.status === 'stopped' \? state\.streamingMessage : null,/,
  );
});

test('WHTEST-1052 offline node shows name not id', () => {
  const picker = read('ChatNodePicker.tsx');
  assert.match(picker, /offlineLabel: \(id: string, name: string \| null\) => string/);
  assert.match(picker, /offlineLabel\(selectedNodeId, nodeNames\?\.get\(selectedNodeId\) \?\? null\)/);
  const composer = read('ChatPage.composer.tsx');
  assert.match(composer, /nodeOffline: \(id, name\) => \(name \?/);
  assert.match(composer, /（离线）/);
  assert.match(composer, /\(Offline\)/);
  const dir = read('chatNodeDirectory.ts');
  assert.match(dir, /\.list\(\{ chatScope: true \}\)/);
  assert.doesNotMatch(dir, /onlineOnly/);
  const page = read('ChatPage.tsx');
  assert.match(page, /useChatNodeDirectory\(canUseNodes\)/);
  assert.match(page, /nodeNames=\{canUseNodes \? nodeNameById : undefined\}/);
});

test('WHTEST-1043 HTML rendered via safe parser, no dangerouslySetInnerHTML', () => {
  const md = read('ChatMarkdown.tsx');
  assert.match(md, /from '\.\/chatHtml'/);
  assert.match(md, /parseSafeHtml/);
  assert.match(md, /matchHtmlElementAt/);
  assert.doesNotMatch(md, /dangerouslySetInnerHTML\s*[:=]/);
  const html = read('chatHtml.ts');
  assert.doesNotMatch(html, /dangerouslySetInnerHTML\s*[:=]/);
  assert.match(html, /DROP_CONTENT_TAGS/);
});

test('WHTEST-994 refresh recovery wiring: session restore + marker + resume', () => {
  const page = read('ChatPage.tsx');
  assert.match(page, /readRememberedSession\(user\?\.id \?\? null\)/);
  assert.match(page, /rememberActiveSession\(user\?\.id \?\? null, activeId\)/);
  assert.match(page, /resolveRefreshRecovery\(detailState\.detail, marker\)/);
  assert.match(page, /resumeTargetId=\{refreshRecovery\?\.messageId \?\? null\}/);
  assert.match(page, /onResumeStopped=\{resumeStoppedTurn\}/);
  const store = read('ChatStreamStore.ts');
  assert.match(store, /markInflightTurn\(/);
  assert.match(store, /clearInflightTurn\(this\.accountUserId, targetId\)/);
});

test('WHTEST-1305: chat dialogs opt out of the antd v6 mask backdrop blur that leaves ghosting', () => {
  const css = read('ChatPage.css');
  // portal 到 body 的 mask 经 :has() 关联带 .chat-dialog-blur-off 面板类的对话域弹窗。
  assert.match(css, /\.ant-modal-root:has\(> \.ant-modal-wrap > \.ant-modal\.chat-dialog-blur-off\) > \.ant-modal-mask/);
  assert.match(css, /backdrop-filter:\s*none/);
  for (const rel of [
    'ChatPage.sessions.tsx',
    'ChatPage.memoryDialog.tsx',
    'ChatPage.ui.tsx',
    'ChatPage.wakeupDialog.tsx',
  ]) {
    const src = read(rel);
    assert.match(src, /className="chat-dialog-blur-off"/, rel + ' passes the blur-off class to AppDialog');
  }
});

test('builder toggle lives inside the + add menu without on/off state text', () => {
  const composer = read('ChatPage.composer.tsx');
  const addMenu = read('ChatComposerAddMenu.tsx');
  // 开关旁不再渲染「已开启 / 已关闭」状态文字，且插件开发模式已收拢到 + 菜单中。
  assert.doesNotMatch(composer, /builderOn|builderOff/);
  assert.doesNotMatch(composer, /composer-builder-state/);
  assert.doesNotMatch(composer, /composer-builder-toggle/);
  assert.match(composer, /<ChatComposerAddMenu[\s\S]*?canPluginBuilder=\{canPluginBuilder\}[\s\S]*?builderLabel=\{copy\.builderLabel\}/);
  assert.match(addMenu, /role="menuitemcheckbox"/);
  assert.match(addMenu, /data-plugin-builder-toggle/);
  assert.match(addMenu, /aria-checked=\{builderActive\}/);
  assert.match(addMenu, /title=\{builderLabel\}/);
  const css = read('ChatPage.composer.css');
  assert.doesNotMatch(css, /composer-builder-state/);
  assert.doesNotMatch(css, /composer-builder-toggle/);
});
