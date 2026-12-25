import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');

function read(relPath: string) {
  return fs.readFileSync(path.join(webSrc, relPath), 'utf8');
}

function count(haystack: string, needle: string) {
  return haystack.split(needle).length - 1;
}

test('quick chat drawer mirrors full chat header actions: refresh messages and context panel', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const chatPage = read('pages/chat/ChatPage.tsx');

  for (const [label, src] of [['QuickChatWidget', widget], ['ChatPage', chatPage]] as const) {
    assert.ok(src.includes('<ChatRefreshIcon />'), label + ' must render the refresh-messages icon');
    assert.ok(src.includes('<ChatLayersIcon />'), label + ' must render the context-panel icon');
    assert.ok(src.includes('aria-pressed={contextOpen}'), label + ' context toggle must expose aria-pressed');
  }
  // 抽屉里的刷新按钮沿用完整页「无会话或详情加载中时禁用」的禁用态。
  assert.ok(widget.includes('disabled={!activeSessionId || detailLoading}'));
  assert.ok(chatPage.includes('disabled={!activeId || detailState.loading}'));
});

test('quick chat session rows reuse the full page rename flow', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const chatPage = read('pages/chat/ChatPage.tsx');
  const sidebar = read('host/quickchat/QuickChatWidget.sidebar.tsx');

  // 重命名复用同一个 RenameSessionDialog（不是平行实现），成功后刷新列表并给提示。
  assert.ok(widget.includes("import { RenameSessionDialog } from '../../pages/chat/ChatPage.sessions';"));
  assert.ok(chatPage.includes("import { ChatSidebar, RenameSessionDialog } from './ChatPage.sessions';"));
  assert.ok(widget.includes('<RenameSessionDialog'));
  assert.ok(widget.includes('await chatApi.renameSession(target.id, title);'));
  assert.ok(widget.includes('void refreshSessions();'));
  assert.ok(widget.includes("push(t.sessionRenamed, 'success');"));

  // 会话行（含置顶主会话）都给出重命名入口。
  assert.equal(count(sidebar, '<ChatPencilIcon />'), 2, 'main + topic session rows must both offer rename');
  assert.ok(sidebar.includes('onRenameSession(session)'));
});

test('quick chat drawer copy for the new actions is symmetrical in zh and en', () => {
  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  // 从 COPY 字典开始切，跳过上面的 `QuickChatCopy` 字段声明（同名键在那里只是类型）。
  const copyStart = copy.indexOf('export const COPY');
  assert.ok(copyStart > 0, 'copy dictionary must be exported');
  const dictionary = copy.slice(copyStart);
  const enIndex = dictionary.indexOf('  en: {');
  assert.ok(enIndex > 0, 'copy dictionary must keep separate zh and en blocks');
  const zh = dictionary.slice(0, enIndex);
  const en = dictionary.slice(enIndex);

  const keys = ['renameSession', 'sessionRenamed', 'refreshMessages', 'contextPanelOpen', 'contextPanelClose'];
  for (const key of keys) {
    const pick = (block: string) => {
      const line = block.split('\n').find((row) => row.trimStart().startsWith(key + ':'));
      return line?.match(/'([^']+)'/)?.[1];
    };
    const zhValue = pick(zh);
    const enValue = pick(en);
    assert.ok(zhValue, 'missing zh copy for ' + key);
    assert.ok(enValue, 'missing en copy for ' + key);
    assert.notEqual(zhValue, enValue, key + ' must be localised, not duplicated');
  }

  // 重命名弹窗本身也必须双语（抽屉与完整页共用，任一处判定都会影响两处）。
  const sessions = read('pages/chat/ChatPage.sessions.tsx');
  assert.ok(sessions.includes("'Rename conversation'"));
  assert.ok(sessions.includes("'重命名会话'"));
  assert.ok(sessions.includes("'Enter a conversation name'"));
});

test('quick chat context pane reuses the full page panel and styles, without literal colours', () => {
  const pane = read('host/quickchat/QuickChatWidget.context.tsx');
  const contextCss = read('pages/chat/ChatPage.context.css');
  const widgetCss = read('host/quickchat/QuickChatWidget.css');

  // 复用完整页的 ChatContextPanel 与同一份数据 / 写操作 hook，不复制平行实现。
  assert.ok(pane.includes("import { ChatContextPanel } from '../../pages/chat/ChatPage.context'"));
  assert.ok(pane.includes('<ChatContextPanel'));
  assert.ok(pane.includes('useChatContext('));
  assert.ok(pane.includes('useChatDataActions('));
  assert.ok(pane.includes('useWakeupActions('));

  // 面板样式从 .page-chat 作用域扩到抽屉，两处共用一套规则。
  assert.ok(contextCss.includes(':is(.page-chat, .qc-context-pane) .chat-context {'));
  assert.ok(!contextCss.split('\n').some((row) => row.startsWith('.page-chat ')), 'no rule may stay scoped to the full page only');

  // 抽屉侧新增样式只用 Token，不写字面色值。
  const paneStart = widgetCss.indexOf('.qc-context-pane {');
  assert.ok(paneStart > 0, 'quick chat drawer must define the context pane overlay');
  const paneRule = widgetCss.slice(paneStart, widgetCss.indexOf('}', paneStart));
  assert.doesNotMatch(paneRule, /#[0-9a-fA-F]{3,8}\b|rgba?\(/, 'context pane rule must use theme tokens');
  assert.ok(paneRule.includes('width: 312px;'));
  assert.ok(paneRule.includes('max-width: 100%;'));
});

test('quick chat drawer shares the full page turn rail: same component, utils and dual-scope styles', () => {
  const messagesTsx = read('host/quickchat/QuickChatWidget.messages.tsx');
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const railTsx = read('pages/chat/ChatTurnRail.tsx');
  const railCss = read('pages/chat/ChatTurnRail.css');

  // 复用完整页的 ChatTurnRail 组件本体与同一套纯逻辑工具（传 language 复用 TURN_RAIL_COPY），不复制平行实现。
  assert.ok(messagesTsx.includes("import { ChatTurnRail } from '../../pages/chat/ChatTurnRail';"));
  assert.ok(messagesTsx.includes('<ChatTurnRail'));
  assert.ok(messagesTsx.includes('language={language}'));
  assert.ok(messagesTsx.includes('buildLiveTurnIndex('));
  assert.ok(messagesTsx.includes('resolveActiveTurnId('));
  // 只钉「平行实现」的代码形态：抽屉侧自建文案字典 / 自建 hovercard JSX 都不允许（注释提及不受限）。
  assert.ok(!messagesTsx.includes('const TURN_RAIL_COPY'), 'drawer must not re-implement rail copy');
  assert.ok(!messagesTsx.includes('chat-turn-hovercard-'), 'drawer must not re-implement the hovercard markup');
  // 轮次不足两轮不显示是组件内建契约（TURN_RAIL_MIN_TURNS），抽屉侧不得自行改阈值。
  assert.doesNotMatch(messagesTsx, /TURN_RAIL_MIN_TURNS/);

  // 抽屉消息行带轮次锚点（tabIndex=-1 供跳转聚焦）；滚动容器内跳转 + IntersectionObserver 同步，与完整页同一套接线。
  assert.ok(messagesTsx.includes('<div className="chat-stage">'));
  assert.ok(messagesTsx.includes('data-turn-anchor={'));
  assert.ok(messagesTsx.includes('[data-turn-anchor="'));
  assert.ok(messagesTsx.includes('IntersectionObserver'));
  assert.ok(messagesTsx.includes('qc-msg--jump-flash'));

  // 跨页跳转：抽屉经同一服务端契约（before_id + until_id，TURN_JUMP_MAX_HOPS 预算）拉历史页，组件只管跳转态。
  assert.ok(widget.includes('const loadUntilMessage = useCallback('));
  assert.ok(widget.includes('TURN_JUMP_MAX_HOPS'));
  assert.ok(widget.includes('untilId: cleanTarget'));
  assert.ok(messagesTsx.includes('onLoadUntilMessage'));
  assert.ok(messagesTsx.includes('releaseSticky()'));

  // 样式按 ChatPage.context.css 先例共用同一份规则：页面作用域扩成 :is(.page-chat, .qc-popover) 双作用域，
  // 不再有仅页面作用域的轨道规则；窄抽屉（≤539px 容器口径）隐藏轨道防挤压。
  assert.ok(railCss.includes(':is(.page-chat, .qc-popover) .chat-turn-rail {'));
  assert.ok(!railCss.split('\n').some((row) => row.startsWith('.page-chat ')), 'no rail rule may stay scoped to the full page only');
  assert.match(railCss, /@container qc-drawer \(max-width: 539px\)/);
  assert.match(railTsx, /computeTurnPopoverPosition\(/);
});

test('quick chat drawer empty state reuses the full page ChatEmpty starters and hides the full-chat entry', () => {
  const messagesTsx = read('host/quickchat/QuickChatWidget.messages.tsx');
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  const messagesCss = read('pages/chat/ChatPage.messages.css');

  // 空会话复用完整页 ChatEmpty（含开场推荐），点推荐走抽屉自己的发送链路（onStarter -> sendMessage）。
  assert.ok(messagesTsx.includes("import { ChatEmpty } from '../../pages/chat/ChatPage.messages';"));
  assert.ok(messagesTsx.includes('<ChatEmpty'));
  assert.ok(widget.includes('onStarter={(text) => void sendMessage(text)}'));
  assert.ok(widget.includes('pluginBuilderMode={builderActive}'));
  // 空态样式与完整页共用同一份规则（双作用域扩展，抽屉宽度下换行不横滚）。
  assert.ok(messagesCss.includes(':is(.page-chat, .qc-popover) .chat-empty {'));
  assert.ok(messagesCss.includes(':is(.page-chat, .qc-popover) .chat-starter {'));

  // 「完整对话」头部入口已按产品要求隐藏：按钮与中英文案成对移除；onOpenFullChat 链路保留（_onOpenFullChat）便于恢复。
  assert.ok(!widget.includes('t.fullChat'), 'full-chat header button must stay hidden');
  assert.ok(!copy.includes('fullChat'), 'fullChat copy must be removed in both languages');
  assert.ok(!copy.includes('messagesEmpty'), 'messagesEmpty copy must be removed together with the empty-text branch');
  assert.ok(widget.includes('onOpenFullChat: _onOpenFullChat'));
  assert.ok(widget.includes('入口按钮已按产品要求隐藏'));
});

test('quick chat composer textarea is taller and not user-resizable', () => {
  const composer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const css = read('host/quickchat/QuickChatWidget.css');

  assert.match(composer, /className="qc-popover-input"\s*\n\s*rows=\{2\}/);
  assert.match(css, /\.qc-composer-box \.qc-popover-input\s*\{[^}]*min-height:\s*72px;/);
  assert.match(css, /\.qc-composer-box \.qc-popover-input\s*\{[^}]*max-height:\s*150px;/);
  assert.match(css, /\.qc-composer-box \.qc-popover-input\s*\{[^}]*resize:\s*none;/);
});

test('quick chat copy has no orphan promptTitle key (WHTEST-1552)', () => {
  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  const composer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  // promptTitle 没有任何消费方（提示语义已并入触发器的 title/aria-label 用 promptDefault），整组键删除，不留死代码。
  assert.ok(!copy.includes('promptTitle'), 'QuickChatWidget.copy must drop the unconsumed promptTitle key');
  assert.ok(!composer.includes('promptTitle') && !widget.includes('promptTitle'));
});

test('quick chat builder toggle renders label and switch only, no on/off state text', () => {
  const composer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  const css = read('host/quickchat/QuickChatWidget.css');

  // 开关旁不再渲染「已开启 / 已关闭」状态文字，且插件开发模式已收拢到 + 菜单中（对齐完整对话页）。
  assert.ok(!copy.includes('builderOn') && !copy.includes('builderOff'), 'copy must drop the builderOn/builderOff state keys');
  assert.ok(!composer.includes('builderOn') && !composer.includes('builderOff'));
  assert.doesNotMatch(composer, /qc-builder-state|qc-builder-toggle|data-active/);
  assert.doesNotMatch(css, /qc-builder-state|qc-builder-toggle/);

  // 快捷对话抽屉复用共享 + 添加菜单，并透传插件开发模式开关状态与回调。
  assert.ok(composer.includes('<ChatComposerAddMenu'), 'quick chat uses the shared + add menu');
  assert.ok(composer.includes('builderLabel={t.builderLabel}'), 'plugin builder label must stay');
  assert.ok(composer.includes('builderToggleAttr="quickchat"'));
  const addMenu = read('pages/chat/ChatComposerAddMenu.tsx');
  assert.ok(addMenu.includes('data-qc-plugin-builder-toggle'));
  assert.ok(addMenu.includes('role="menuitemcheckbox"'));
});

test('composer bottom is one row: tools and config/send share the same bar (t-1449, t-1456)', () => {
  const chatComposer = read('pages/chat/ChatPage.composer.tsx');
  const chatCss = read('pages/chat/ChatPage.composer.css');
  const qcComposer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const qcCss = read('host/quickchat/QuickChatWidget.css');

  for (const [label, src, barClass, actionsClass, footerClass] of [
    ['ChatPage', chatComposer, 'composer-bar', 'composer-actions', 'composer-footer'],
    ['QuickChatWidget', qcComposer, 'qc-composer-bar', 'qc-composer-actions', 'qc-composer-footer'],
  ] as const) {
    // 单行结构：工具行与配置 / 发送同处一个 bar 容器（左工具行 + 添加菜单 → 节点；右 actions 组 胶囊 → 语音 → 发送键）。
    const barAt = src.indexOf(`<div className="${barClass}">`);
    const flowAt = src.indexOf('<div className="toolbar-flow"');
    const actionsAt = src.indexOf(`<div className="${actionsClass}">`);
    const capsuleAt = src.indexOf('<ChatConfigPopover');
    const sendAt = src.indexOf('<ChatSendWithContextRing');
    assert.ok(barAt >= 0, label + ': single-row composer bar must exist');
    assert.ok(flowAt > barAt, label + ': tool flow must render inside the single-row bar');
    assert.ok(actionsAt > flowAt, label + ': actions group must render inside the same single-row bar');
    assert.ok(
      capsuleAt > actionsAt && sendAt > capsuleAt,
      label + ': config capsule must render inside the actions group, before the send key',
    );
    // 原第二层 footer 容器不得回归。
    assert.ok(!src.includes(footerClass), label + ': two-row footer container must stay removed');
  }

  // 提示词胶囊移出底栏（t-1466 / t-1468）：空会话态在对话盒子（composer-box，带边框输入容器）外上方一行——
  // composer-top 行是 .composer 容器的直接子节点、先于 composer-box 开标签渲染（盒子边框之外、左对齐、间距 8px）；
  // 底栏左工具行为 + 添加菜单（图片 / 插件开发模式）→ 节点选择，右 actions 组为 模型胶囊 → 语音（插件 Slot）→ 发送键（t-1473 话筒右移）。
  const chatComposerAt = chatComposer.indexOf('<div className="composer">');
  const chatTopAt = chatComposer.indexOf('composer-top');
  const chatCapsuleAt = chatComposer.indexOf('<ChatPromptTrigger');
  const chatBoxOpenAt = chatComposer.indexOf('composer-box${');
  const chatTextareaAt = chatComposer.indexOf('<Input.TextArea');
  const chatBarAt = chatComposer.indexOf('<div className="composer-bar">');
  assert.ok(chatComposerAt > 0 && chatTopAt > chatComposerAt, 'ChatPage capsule row is a child of the composer container');
  assert.ok(chatTopAt > 0 && chatCapsuleAt > chatTopAt, 'ChatPage prompt capsule renders inside the composer-top row');
  assert.ok(
    chatBoxOpenAt > chatTopAt,
    'ChatPage capsule row renders outside the bordered composer box, above it',
  );
  assert.ok(
    chatTopAt < chatTextareaAt,
    'ChatPage prompt capsule row sits above the textarea',
  );
  assert.ok(
    !chatComposer.slice(chatBarAt).includes('<ChatPromptTrigger'),
    'ChatPage bottom bar no longer renders the prompt capsule',
  );
  assert.ok(chatComposer.includes('!builderActive && !sessionStarted ? ('));
  const chatAddAt = chatComposer.indexOf('<ChatComposerAddMenu');
  const chatFlowAt = chatComposer.indexOf('<div className="toolbar-flow"');
  const chatNodeAt = chatComposer.indexOf('<ChatNodePicker');
  const chatActionsAt = chatComposer.indexOf('<div className="composer-actions">');
  const chatVoiceAt = chatComposer.indexOf('<ChatComposerActionSlot');
  const chatCapsuleCfgAt = chatComposer.indexOf('<ChatConfigPopover');
  const chatSendAt = chatComposer.indexOf('<ChatSendWithContextRing');
  assert.ok(chatNodeAt > 0, 'ChatPage node picker must stay in the tool flow');
  assert.ok(
    chatAddAt > chatFlowAt && chatAddAt < chatNodeAt,
    'ChatPage + add menu sits first in the tool flow, before the node picker',
  );
  const chatApprovalAt = chatComposer.indexOf('<ChatApprovalPolicyPicker');
  assert.ok(
    chatApprovalAt > chatAddAt && chatApprovalAt < chatNodeAt,
    'ChatPage approval policy picker sits between the + add menu and the node picker',
  );
  assert.ok(
    chatNodeAt < chatActionsAt,
    'ChatPage node picker stays left of the actions group',
  );
  // 话筒移到右组（t-1473）：语音 Slot 在模型胶囊之后、发送键之前。
  assert.ok(
    chatVoiceAt > chatActionsAt && chatVoiceAt > chatCapsuleCfgAt && chatVoiceAt < chatSendAt,
    'ChatPage voice slot renders inside the actions group, between the config capsule and the send key',
  );
  const qcFootAt = qcComposer.indexOf('<footer className="qc-popover-foot">');
  const qcTopAt = qcComposer.indexOf('qc-composer-top');
  const qcCapsuleAt = qcComposer.indexOf('<ChatPromptTrigger');
  const qcBoxOpenAt = qcComposer.indexOf('qc-composer-box${');
  const qcTextareaAt = qcComposer.indexOf('<Input.TextArea');
  const qcBarAt = qcComposer.indexOf('<div className="qc-composer-bar">');
  assert.ok(qcFootAt > 0 && qcTopAt > qcFootAt, 'QuickChat capsule row is a child of the popover footer');
  assert.ok(qcTopAt > 0 && qcCapsuleAt > qcTopAt, 'QuickChat prompt capsule renders inside the qc-composer-top row');
  assert.ok(
    qcBoxOpenAt > qcTopAt,
    'QuickChat capsule row renders outside the bordered composer box, above it',
  );
  assert.ok(
    qcTopAt < qcTextareaAt,
    'QuickChat prompt capsule row sits above the textarea',
  );
  assert.ok(
    !qcComposer.slice(qcBarAt).includes('<ChatPromptTrigger'),
    'QuickChat bottom bar no longer renders the prompt capsule',
  );
  assert.ok(qcComposer.includes('!builderActive && onOpenPrompts && !sessionStarted ? ('));
  const qcAddAt = qcComposer.indexOf('<ChatComposerAddMenu');
  const qcFlowAt = qcComposer.indexOf('<div className="toolbar-flow"');
  const qcNodeAt = qcComposer.indexOf('<ChatNodePicker');
  const qcActionsAt = qcComposer.indexOf('<div className="qc-composer-actions">');
  const qcVoiceAt = qcComposer.indexOf('<ChatComposerActionSlot');
  const qcCapsuleCfgAt = qcComposer.indexOf('<ChatConfigPopover');
  const qcSendAt = qcComposer.indexOf('<ChatSendWithContextRing');
  assert.ok(qcNodeAt > 0, 'QuickChat node picker must stay in the tool flow');
  assert.ok(
    qcAddAt > qcFlowAt && qcAddAt < qcNodeAt,
    'QuickChat + add menu sits first in the tool flow, before the node picker',
  );
  const qcApprovalAt = qcComposer.indexOf('<ChatApprovalPolicyPicker');
  assert.ok(
    qcApprovalAt > qcAddAt && qcApprovalAt < qcNodeAt,
    'QuickChat approval policy picker sits between the + add menu and the node picker',
  );
  assert.ok(
    qcNodeAt < qcActionsAt,
    'QuickChat node picker stays left of the actions group',
  );
  // 话筒移到右组（t-1473）：语音 Slot 在模型胶囊之后、发送键之前。
  assert.ok(
    qcVoiceAt > qcActionsAt && qcVoiceAt > qcCapsuleCfgAt && qcVoiceAt < qcSendAt,
    'QuickChat voice slot renders inside the actions group, between the config capsule and the send key',
  );

  // 禁用原因提示与工具 / 配置同在一行：位于 bar 内、actions 组左侧，弹性省略不占独立层。
  const reasonAt = chatComposer.indexOf('composer-disabled-reason');
  assert.ok(
    reasonAt >= 0 && reasonAt > chatBarAt && reasonAt < chatActionsAt,
    'disabled reason stays on the single row, left of the actions group',
  );

  // CSS 同步：两层的 footer 规则（含第二层顶部分隔线）一并移除。
  assert.ok(!chatCss.includes('composer-footer'), 'ChatPage composer css must drop the footer layer');
  assert.ok(!qcCss.includes('qc-composer-footer'), 'QuickChat composer css must drop the footer layer');
});

test('prompt capsule follows the session state: outside above the bordered box when empty, beside the header title once messages exist (t-1466)', () => {
  const chatComposer = read('pages/chat/ChatPage.composer.tsx');
  const chatCss = read('pages/chat/ChatPage.composer.css');
  const chatPage = read('pages/chat/ChatPage.tsx');
  const qcComposer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const qcCss = read('host/quickchat/QuickChatWidget.css');
  const qcWidget = read('host/quickchat/QuickChatWidget.tsx');

  // 会话状态单一事实源：会话已有消息（含发送中的 pendingUser）即进入对话态。
  assert.ok(
    chatPage.includes('activeDetail?.messages.length ?? 0) > 0 || Boolean(stream.pendingUser)'),
    'ChatPage derives the conversation state from session messages',
  );
  assert.ok(
    qcWidget.includes('activeDetail?.messages.length ?? 0) > 0 || Boolean(visiblePendingUser)'),
    'QuickChat derives the conversation state from session messages',
  );

  // 空会话态：胶囊只由 composer 在对话盒子外上方渲染（composer-top / qc-composer-top 位于盒子开标签之外）。
  assert.ok(chatComposer.includes('!builderActive && !sessionStarted ? ('));
  assert.ok(qcComposer.includes('!builderActive && onOpenPrompts && !sessionStarted ? ('));
  // 胶囊行脱离盒子边框独立成行：与盒子（780px 列 / 抽屉 foot 全宽）同宽左对齐、间距 8px。
  const chatTopRule = chatCss.match(/\.page-chat \.composer-top\s*\{[^}]*\}/);
  assert.ok(
    chatTopRule !== null && chatTopRule[0].includes('margin: 0 auto 8px'),
    'ChatPage composer css floats the capsule row above the bordered box with an 8px gap',
  );
  const qcTopRule = qcCss.match(/\.qc-composer-top\s*\{[^}]*\}/);
  assert.ok(
    qcTopRule !== null && qcTopRule[0].includes('margin: 0 0 8px'),
    'QuickChat css floats the capsule row above the bordered box with an 8px gap',
  );

  // 对话态：胶囊移到头部标题旁（完整页 chat-head 标题行；抽屉 qc-popover-title），且底栏不再渲染。
  const chatHeadAt = chatPage.indexOf('<header className="chat-head">');
  const chatTitleAt = chatPage.indexOf('chat-head-title-text', chatHeadAt);
  const chatHeadCapsuleAt = chatPage.indexOf('<ChatPromptTrigger', chatHeadAt);
  const chatHeadActionsAt = chatPage.indexOf('<div className="chat-head-actions">', chatHeadAt);
  assert.ok(chatHeadCapsuleAt > 0, 'ChatPage header renders the prompt capsule in the conversation state');
  assert.ok(
    chatTitleAt > 0 && chatTitleAt < chatHeadCapsuleAt,
    'ChatPage header capsule sits beside the session title',
  );
  assert.ok(
    chatHeadActionsAt > chatHeadCapsuleAt,
    'ChatPage header capsule stays inside the title row, before the header actions',
  );

  const qcTitleAt = qcWidget.indexOf('className="qc-popover-title"');
  const qcHeadCapsuleAt = qcWidget.indexOf('<ChatPromptTrigger', qcTitleAt);
  assert.ok(qcTitleAt > 0 && qcHeadCapsuleAt > 0, 'QuickChat drawer header renders the prompt capsule in the conversation state');
  assert.ok(
    qcWidget.indexOf('</header>', qcTitleAt) > qcHeadCapsuleAt,
    'QuickChat header capsule stays inside the popover header',
  );
  assert.ok(qcCss.includes('.qc-popover-title .chat-prompt-trigger'), 'QuickChat css styles the header capsule');

  // 状态传递：composer 与头部由同一状态门控，任一时刻只有一处渲染（就近单实例不闪烁）。
  assert.ok(chatPage.includes('sessionStarted={chatSessionStarted}'));
  assert.ok(qcWidget.includes('sessionStarted={qcSessionStarted}'));
});

test('conversation-state prompt capsule keeps a 12px spacing step from the header title (t-1471)', () => {
  const chatHeadCss = read('pages/chat/ChatPage.messages.css');
  const chatComposerCss = read('pages/chat/ChatPage.composer.css');
  const qcCss = read('host/quickchat/QuickChatWidget.css');

  // 完整对话页：标题行容器 6px gap 保持不变，头部胶囊加 6px 起始外距，合计 12px 一档。
  assert.match(
    chatHeadCss,
    /\.page-chat \.chat-head \.ellipsis-title \s*\{[^}]*gap:\s*6px;/,
    'ChatPage title-row container gap must stay 6px (6px gap + 6px margin = 12px)',
  );
  assert.match(
    chatComposerCss,
    /\.page-chat \.chat-head \.ellipsis-title \.chat-prompt-trigger\s*\{[^}]*margin-inline-start:\s*6px;/,
    'ChatPage header capsule must carry an inline-start margin toward the title',
  );
  // 外距只挂在头部标题行：输入框上方的空会话形态（composer-top）不得继承。
  assert.equal(
    count(chatComposerCss, 'margin-inline-start'),
    1,
    'ChatPage composer css must keep the margin scoped to the header capsule only',
  );

  // 快捷对话抽屉：标题容器（仅标题与胶囊两项）直接以 12px gap 拉开与胶囊的距离。
  const qcTitleAt = qcCss.indexOf('.qc-popover-title {');
  assert.ok(qcTitleAt > 0, 'QuickChat css must define the popover title container');
  assert.match(
    qcCss.slice(qcTitleAt, qcCss.indexOf('}', qcTitleAt)),
    /gap:\s*12px;/,
    'QuickChat title container must keep a 12px gap to the capsule',
  );
});

test('conversation-state capsule text and icon follow the session title font token (t-1472)', () => {
  const chatComposerCss = read('pages/chat/ChatPage.composer.css');
  const qcCss = read('host/quickchat/QuickChatWidget.css');
  const nodePickerCss = read('pages/chat/ChatNodePicker.css');
  const commonScss = read('styles/_common.scss');

  // 标题字号事实源：两处对话态标题都是 ellipsis-title--sm（--fs-sm），胶囊跟随同一 Token。
  const smRuleAt = commonScss.indexOf('&--sm');
  const smRule = commonScss.slice(smRuleAt, commonScss.indexOf('}', smRuleAt));
  assert.ok(smRule.includes('font-size: var(--fs-sm)'), 'session title uses the --fs-sm token');

  // 完整对话页头部：胶囊文字 = 标题字号 Token，图标（spark / caret）随同一 Token 同高。
  const chatTriggerAt = chatComposerCss.indexOf('.page-chat .chat-head .ellipsis-title .chat-prompt-trigger {');
  const chatTriggerRule = chatComposerCss.slice(chatTriggerAt, chatComposerCss.indexOf('}', chatTriggerAt));
  assert.ok(
    chatTriggerRule.includes('font-size: var(--fs-sm)'),
    'ChatPage header capsule text uses the title font token',
  );
  const chatSvgAt = chatComposerCss.indexOf('.page-chat .chat-head .ellipsis-title .chat-prompt-trigger svg {');
  const chatSvgRule = chatComposerCss.slice(chatSvgAt, chatComposerCss.indexOf('}', chatSvgAt));
  assert.ok(
    chatSvgRule.includes('width: var(--fs-sm)') && chatSvgRule.includes('height: var(--fs-sm)'),
    'ChatPage header capsule icon tracks the title font token',
  );

  // 快捷对话抽屉头部同款处理。
  assert.match(
    qcCss,
    /\.qc-popover-title \.chat-prompt-trigger \{[^}]*font-size: var\(--fs-sm\);/,
    'QuickChat header capsule text uses the title font token',
  );
  assert.match(
    qcCss,
    /\.qc-popover-title \.chat-prompt-trigger svg \{[^}]*width: var\(--fs-sm\);[^}]*height: var\(--fs-sm\);/,
    'QuickChat header capsule icon tracks the title font token',
  );

  // 空会话态（输入框上方）不回退：两处小胶囊图标仍是 20px，基础触发器仍是 --fs-xs 档 + 28px 最小高。
  assert.match(
    chatComposerCss,
    /\.page-chat \.composer-top \.chat-prompt-trigger svg \{[^}]*width: 20px;/,
    'ChatPage empty-state capsule keeps the 20px icon',
  );
  assert.match(
    qcCss,
    /\.qc-composer-top \.chat-prompt-trigger svg \{[^}]*width: 20px;/,
    'QuickChat empty-state capsule keeps the 20px icon',
  );
  const baseAt = nodePickerCss.indexOf('.chat-prompt-trigger {');
  const baseRule = nodePickerCss.slice(baseAt, nodePickerCss.indexOf('}', baseAt));
  assert.ok(baseRule.includes('font-size: var(--fs-xs)'), 'base pill keeps the compact font');
  assert.ok(baseRule.includes('min-block-size: 28px'), 'base pill keeps its height');
});

test('current project pill sits before the prompt capsule above the composer box (t-1470)', () => {
  const chatComposer = read('pages/chat/ChatPage.composer.tsx');
  const chatComposerCss = read('pages/chat/ChatPage.composer.css');
  const chatPage = read('pages/chat/ChatPage.tsx');
  const qcComposer = read('host/quickchat/QuickChatWidget.composer.tsx');
  const qcCss = read('host/quickchat/QuickChatWidget.css');
  const qcWidget = read('host/quickchat/QuickChatWidget.tsx');
  const nodePickerCss = read('pages/chat/ChatNodePicker.css');

  // 取数口径：两侧同一口径 —— 项目层 useProjectLayer() 的当前项目（layerProject.name）优先；
  // 平台层（完整对话页 /app/chat 是平台层 URL，useProjectLayer() 恒空）回落到会话绑定的 projectName 快照。
  assert.ok(
    chatPage.includes('project: layerProject } = useProjectLayer()'),
    'ChatPage takes the current project name from useProjectLayer',
  );
  assert.ok(chatPage.includes('projectName={layerProject?.name ?? tokenSession?.projectName ?? undefined}'));
  assert.ok(
    qcWidget.includes('project: layerProject } = useProjectLayer()'),
    'QuickChat takes the current project name from useProjectLayer',
  );
  assert.ok(qcWidget.includes('projectName={layerProject?.name ?? activeSession?.projectName ?? undefined}'));

  // 盒子上方行（提示词胶囊所在的盒子边框之外一行，新结构）：项目胶囊在前、提示词胶囊在后，
  // 行整体先于带边框 composer-box 开标签渲染（盒子边框之外、左对齐）。
  for (const [label, src, rowClass, boxOpenNeedle] of [
    ['ChatPage', chatComposer, 'composer-top', 'composer-box${'],
    ['QuickChatWidget', qcComposer, 'qc-composer-top', 'qc-composer-box${'],
  ] as const) {
    const rowAt = src.indexOf(rowClass);
    const pillAt = src.indexOf('<ChatProjectPill');
    const capsuleAt = src.indexOf('<ChatPromptTrigger');
    const boxOpenAt = src.indexOf(boxOpenNeedle);
    assert.ok(rowAt > 0, label + ': composer top row must exist');
    assert.ok(pillAt > rowAt, label + ': project pill renders inside the composer top row');
    assert.ok(pillAt < capsuleAt, label + ': project pill sits before the prompt capsule');
    assert.ok(
      pillAt < boxOpenAt,
      label + ': project pill renders above the bordered composer box (outside it)',
    );
  }

  // 纯展示：胶囊是 span（不是按钮），没有下拉或换项目交互入口。
  assert.ok(!chatComposer.includes('chat-project-pill" onClick'), 'project pill must stay display-only');
  assert.ok(!qcComposer.includes('chat-project-pill" onClick'), 'project pill must stay display-only');

  // 形态与提示词胶囊一致：共享胶囊样式（浅色小胶囊、项目名过长省略），盒子上方行内图标同为 20px。
  assert.ok(nodePickerCss.includes('.chat-project-pill'), 'shared pill style lives with the other chat pills');
  assert.ok(nodePickerCss.includes('.chat-project-name'), 'project name keeps its ellipsis clip');
  assert.ok(chatComposerCss.includes('.composer-top .chat-project-pill svg'));
  assert.ok(qcCss.includes('.qc-composer-top .chat-project-pill svg'));
});

test('voice button keeps its pre-move shell and icon size in both actions groups (t-1475)', () => {
  const nodePickerCss = read('pages/chat/ChatNodePicker.css');
  const voiceCss = read('pages/chat/ChatComposerVoiceAction.css');

  // 壳规则经 :where() 零特异性列表同时覆盖左工具行与完整页 / 快捷抽屉两个 actions 组：
  // 特异性与声明与移位前完全一致，视觉不变。
  assert.match(
    nodePickerCss,
    /:where\(\.toolbar-flow, \.composer-actions, \.qc-composer-actions\) \.chat-toolbar-btn \{/,
    'shell rule scope covers toolbar-flow and both actions groups',
  );
  const shellAt = nodePickerCss.indexOf(':where(.toolbar-flow, .composer-actions, .qc-composer-actions) .chat-toolbar-btn {');
  const shellRule = nodePickerCss.slice(shellAt, nodePickerCss.indexOf('}', shellAt));
  assert.ok(shellRule.includes('min-block-size: 28px'), 'shell keeps its 28px min height');

  // 图标 20px 规则同样列出三个容器。
  assert.match(
    nodePickerCss,
    /\.toolbar-flow \.chat-toolbar-btn svg,\s*\.composer-actions \.chat-toolbar-btn svg,\s*\.qc-composer-actions \.chat-toolbar-btn svg \{/,
    '20px icon rule lists all three containers',
  );

  // 话筒自身兜底：28x28 方形壳 + 20px 图标，视觉与移位前一致（完整页与快捷对话抽屉共用同一条规则）。
  const btnAt = voiceCss.indexOf('.chat-voice-btn {');
  const btnRule = voiceCss.slice(btnAt, voiceCss.indexOf('}', btnAt));
  assert.ok(btnRule.includes('width: 28px') && btnRule.includes('height: 28px'), 'voice shell stays 28x28');
  const svgAt = voiceCss.indexOf('.chat-voice-btn svg {');
  const svgRule = voiceCss.slice(svgAt, voiceCss.indexOf('}', svgAt));
  assert.ok(svgRule.includes('width: 20px') && svgRule.includes('height: 20px'), 'voice icon stays 20px');
});

