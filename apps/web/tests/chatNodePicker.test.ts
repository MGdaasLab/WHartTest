import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

test('useOnlineNodes fetches cross-project chat_scope=true online nodes', () => {
  const api = fs.readFileSync(path.join(webSrc, 'pages/nodes/Nodes.api.ts'), 'utf8');
  assert.match(api, /if \(options\.chatScope\) params\.set\('chat_scope', 'true'\);/);
  assert.match(api, /nodesApi\s*\n\s*\.list\(\{ onlineOnly: true, chatScope: true \}\)/);
});

test('ChatNodePicker renders online node options without project bindings and uses standalone theme-token CSS', () => {
  const picker = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatNodePicker.tsx'), 'utf8');
  assert.match(picker, /import '\.\/ChatNodePicker\.css';/);
  assert.doesNotMatch(picker, /boundProjects/);
  assert.doesNotMatch(picker, /chat-node-trigger-project/);
  assert.doesNotMatch(picker, /chat-node-project-tag/);
  assert.match(picker, /aria-label=\{triggerAccessibleName\}/);

  const css = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatNodePicker.css'), 'utf8');
  const cssNoComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
  assert.match(cssNoComments, /@media \(forced-colors: active\)/);
  assert.match(cssNoComments, /min-block-size:\s*28px/);
  assert.doesNotMatch(cssNoComments, /#[0-9a-fA-F]{3,8}\b/);
  assert.match(
    cssNoComments,
    /\.chat-node-option-main \.qc-config-option-label \{[^}]*flex: 1 1 auto;[^}]*min-width: 0;/,
    'node option label fills the left side and pushes meta/check to the right',
  );
});

test('toolbar-flow action buttons share one shell and use 20px icons', () => {
  const upload = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatImageAttachments.tsx'), 'utf8');
  const addMenu = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatComposerAddMenu.tsx'), 'utf8');
  const addMenuCss = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatComposerAddMenu.css'), 'utf8');
  const voice = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatComposerVoiceAction.tsx'), 'utf8');
  const fullComposer = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.composer.tsx'), 'utf8');
  const quickComposer = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.composer.tsx'), 'utf8');
  const picker = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatNodePicker.tsx'), 'utf8');

  assert.match(upload, /className:\s*'chat-toolbar-btn chat-toolbar-btn--icon chat-img-upload-btn'/);
  assert.match(addMenu, /chat-toolbar-btn chat-toolbar-btn--icon chat-add-menu-trigger/);
  assert.match(addMenu, /<Plus\b/);
  assert.ok(
    addMenu.indexOf('role="menuitem"') < addMenu.indexOf('role="menuitemcheckbox"'),
    'add menu lists image first and plugin builder mode second',
  );
  assert.doesNotMatch(addMenu, /<button\b|<input\b/, 'add menu uses antd Button/Upload instead of native tags');
  assert.doesNotMatch(addMenuCss.replace(/\/\*[\s\S]*?\*\//g, ''), /#[0-9a-fA-F]{3,8}\b/, 'add menu CSS uses theme tokens only');
  assert.match(voice, /className="chat-toolbar-btn chat-toolbar-btn--icon chat-voice-btn"/);
  // 提示词胶囊抽到共享 ChatPromptTrigger（完整页 spark 图标 / 快捷对话抽屉 Astroid 图标），形态同壳。
  assert.match(fullComposer, /className="chat-toolbar-btn chat-prompt-trigger"/);
  assert.match(quickComposer, /<ChatPromptTrigger/);
  assert.match(quickComposer, /icon=\{<Astroid \/>\}/);
  // 触发器保持纯图标（无节点名 label / caret）：存在在线节点时右上角显示小绿点，
  // 选中节点名只进 title 与 aria-label（triggerAccessibleName），详细状态在菜单选项里。
  assert.match(picker, /className="chat-toolbar-btn chat-toolbar-btn--icon chat-node-trigger"/);
  assert.match(picker, /IconDeviceDesktopFilled size=\{16\}/);
  assert.match(picker, /const hasOnlineNode = onlineNodes\.length > 0;/);
  assert.match(picker, /hasOnlineNode \? \(\s*<span className="chat-node-dot chat-node-trigger-dot is-online" aria-hidden="true" \/>\s*\) : null/);
  assert.doesNotMatch(picker, /chat-node-label/);
  assert.doesNotMatch(picker, /ChatChevronIcon/);
  assert.doesNotMatch(picker, /hasSelection/);
  assert.match(picker, /chat-node-dot is-online/);
  assert.match(picker, /aria-selected=\{selected\}/);
  assert.match(
    picker,
    /<span className="qc-config-check" aria-hidden="true">\s*<AppCheckMark \/>/,
    'selected option uses the shared Check icon instead of a text tick',
  );

  const css = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatNodePicker.css'), 'utf8');
  // 话筒移到右侧 actions 组（t-1473/t-1475）后，壳规则经 :where() 零特异性列表同时覆盖原 toolbar-flow
  // 与两个 actions 组，特异性与声明与移位前完全一致；图标 20px 规则同样列出三个容器。
  assert.match(css, /:where\(\.toolbar-flow, \.composer-actions, \.qc-composer-actions\) \.chat-toolbar-btn\s*\{/);
  assert.match(
    css,
    /\.toolbar-flow \.chat-toolbar-btn svg,\s*\.composer-actions \.chat-toolbar-btn svg,\s*\.qc-composer-actions \.chat-toolbar-btn svg\s*\{\s*[^}]*width:\s*20px;\s*[^}]*height:\s*20px;/,
  );
});

test('QuickChat drawer aligns bottom composer with full chat (node picker, prompts, and nodeId handoff)', () => {
  const widget = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.tsx'), 'utf8');
  assert.match(widget, /const canUseNodes = can\('node\.exec'\) \|\| can\('node\.manage'\);/);
  assert.match(widget, /useOnlineNodes\(/);
  assert.match(widget, /usePrompts\(/);
  assert.match(widget, /currentProjectId:\s*layerProjectId \?\? ''/);
  // 节点选择经 applySelectedNodeId（state + ref 双写）进发送载荷：cef55775 把读值改成 ref，
  // 防 pendingNodeId 继承 / 自动发送等异步路径拿到过期闭包；契约不变——选中的节点写入 executionTarget。
  assert.match(widget, /onNodeIdChange=\{applySelectedNodeId\}/);
  assert.match(
    widget,
    /executionTarget: selectedNodeIdRef\.current\s*\?\s*\{ mode: 'node', nodeId: selectedNodeIdRef\.current \}\s*:\s*null/,
  );
  assert.match(widget, /<PromptDrawer/);

  const composer = fs.readFileSync(
    path.join(webSrc, 'host/quickchat/QuickChatWidget.composer.tsx'),
    'utf8',
  );
  assert.match(composer, /<ChatNodePicker/);
  assert.match(composer, /<ChatPromptTrigger/);
  assert.match(composer, /icon=\{<Astroid \/>\}/);

  const fullComposer = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.composer.tsx'), 'utf8');
  const qcCopy = fs.readFileSync(path.join(webSrc, 'host/quickchat/QuickChatWidget.copy.ts'), 'utf8');
  assert.match(fullComposer, /nodeNone:\s*'智能选择'/);
  assert.match(fullComposer, /nodeNone:\s*'Smart select'/);
  assert.match(qcCopy, /nodeNone:\s*'智能选择'/);
  assert.match(qcCopy, /nodeNone:\s*'Smart select'/);
  assert.doesNotMatch(fullComposer, /不指定节点/);
  assert.doesNotMatch(qcCopy, /仅对话/);
  assert.doesNotMatch(fullComposer, /layer === 'project' && !builderActive/);
  // t-1466 提示词胶囊按会话状态就近渲染：空会话在输入框上方（!builderActive && !sessionStarted），
  // 有消息后移到头部标题旁（ChatPage 按同一状态渲染，两处互斥不闪烁）。
  assert.match(fullComposer, /\{!builderActive && !sessionStarted \? \(/);

  const shell = fs.readFileSync(path.join(webSrc, 'host/AppShell.tsx'), 'utf8');
  assert.match(shell, /if \(nodeId\)\s*params\.set\(["']nodeId["'], nodeId\);/);

  const chatPage = fs.readFileSync(path.join(webSrc, 'pages/chat/ChatPage.tsx'), 'utf8');
  assert.match(chatPage, /readQueryParam\(locationPath, 'nodeId'\)/);
});
