/**
 * 快捷对话抽屉与完整对话页的操作对齐：会话行可重命名、头部有「刷新消息」与「上下文面板」，
 * 上下文面板复用完整页的 ChatContextPanel（不另造面板），唤醒规则的写操作两处共用一份。
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import assert from 'node:assert/strict';
import { fileURLToPath } from 'node:url';

const webSrc = fileURLToPath(new URL('../src', import.meta.url));
const read = (rel: string) => readFileSync(path.join(webSrc, rel), 'utf8');

test('QuickChatWidget header exposes refresh-messages and context-panel toggles like the full chat page', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const chatPage = read('pages/chat/ChatPage.tsx');

  // 刷新消息：同一图标、同一禁用条件（没有当前会话或详情加载中）、走抽屉自己的详情加载
  assert.match(widget, /aria-label=\{t\.refreshMessages\}/);
  assert.match(widget, /disabled=\{!activeSessionId \|\| detailLoading\}/);
  assert.match(widget, /void loadSessionDetail\(activeSessionId\)/);
  assert.match(widget, /<ChatRefreshIcon \/>/);
  assert.match(chatPage, /<ChatRefreshIcon \/>/);

  // 上下文面板：按钮态同完整页（aria-pressed + is-active），Esc 在面板打开时不关抽屉
  assert.match(widget, /aria-controls="qc-context-pane"/);
  assert.match(widget, /aria-pressed=\{contextOpen\}/);
  assert.match(widget, /aria-label=\{contextOpen \? t\.contextPanelClose : t\.contextPanelOpen\}/);
  assert.match(widget, /btn-ghost\$\{contextOpen \? ' is-active' : ''\}/);
  assert.match(widget, /<ChatLayersIcon \/>/);
  assert.match(chatPage, /aria-pressed=\{contextOpen\}/);
  assert.match(widget, /!promptsOpen && !contextOpen && !document\.querySelector\('dialog\[open\]'\)/);
  // 面板与会话列表都是抽屉里的覆盖层：打开一个关掉另一个
  assert.match(widget, /setContextOpen\(\(prev\) => !prev\);\s*setSidebarOpen\(false\);/);
  assert.match(widget, /setSidebarOpen\(\(prev\) => !prev\);\s*setContextOpen\(false\);/);
});

test('QuickChat session sidebar defaults to expanded (wide drawers) and resets on every drawer open', () => {
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const css = read('host/quickchat/QuickChatWidget.css');
  const layout = read('host/quickchat/QuickChatWidget.layout.ts');

  // 默认展开（用户要求「这个改为默认展开」）：初始值走同一份口径函数，不回退到字面 false
  assert.match(widget, /const \[sidebarOpen, setSidebarOpen\] = useState\(defaultSidebarOpen\);/);
  // 抽屉常驻挂载（不可见时才 return null），关掉再开不会重挂：每次打开都重置回默认展开，
  // 不在两次打开之间记忆上次的手动开关（也不新增偏好存储）
  assert.match(
    widget,
    /useEffect\(\(\) => \{\s*if \(ctrl\.panelOpen\) setSidebarOpen\(defaultSidebarOpen\(\)\);\s*\}, \[ctrl\.panelOpen\]\);/,
  );

  // 宽窄口径与 CSS 同源：抽屉有效宽度 ≥ 窄抽屉阈值才算宽抽屉；更窄的抽屉里列表是带遮罩浮层，默认收起
  assert.match(widget, /drawerWidth >= NARROW_DRAWER_THRESHOLD/);
  assert.match(layout, /export const NARROW_DRAWER_THRESHOLD = 750;/);
  assert.match(widget, /Math\.min\(readStoredDrawerWidth\(\), viewport - QC_DRAWER_INSET_PX \* 2\)/);
  // ≤640px 抽屉全屏（width:100vw），有效宽度按视口算；浮层回落（遮罩 + 侧栏叠加）仍由容器查询负责
  assert.match(widget, /viewport <= DRAWER_MOBILE_BREAKPOINT/);
  assert.match(css, /@container qc-drawer \(max-width: 749px\) \{\s*\.qc-sidebar-scrim \{/);
});

test('QuickChat context pane reuses the full-page ChatContextPanel, its dialogs and shared action hooks', () => {
  const pane = read('host/quickchat/QuickChatWidget.context.tsx');
  assert.match(pane, /import \{ ChatContextPanel \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.context'/);
  assert.match(pane, /<ChatContextPanel\b/);
  for (const dialog of ['WakeupEditorDialog', 'WakeupRunsDialog', 'MemoryEditorDialog', 'MemoryMarkdownDialog', 'ConfirmDialog']) {
    assert.match(pane, new RegExp('<' + dialog + '\\b'), dialog);
  }
  assert.match(pane, /useChatContext\(/);
  assert.match(pane, /useMemories\(/);
  assert.match(pane, /useWakeups\(/);
  assert.match(pane, /useChatDataActions\(/);
  assert.match(pane, /useWakeupActions\(/);
  // 只在打开时挂载：关掉即卸载，不在后台拉上下文 / 记忆 / 唤醒；且挂在 .qc-workspace 内（覆盖层只盖抽屉正文）
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  const workspaceAt = widget.indexOf('className="qc-workspace"');
  const paneAt = widget.indexOf('{contextOpen ? (');
  const sectionEnd = widget.indexOf('</section>', workspaceAt);
  assert.ok(workspaceAt > 0 && paneAt > workspaceAt && paneAt < sectionEnd, 'context pane must be mounted inside .qc-workspace');
  assert.match(widget, /\{contextOpen \? \(\s*<QuickChatContextPane/);

  // 面板样式同一份：ChatPage.context.css 以 .qc-context-pane 为第二个作用域，抽屉侧只补覆盖层定位
  const ctxCss = read('pages/chat/ChatPage.context.css');
  assert.match(ctxCss, /:is\(\.page-chat, \.qc-context-pane\) \.chat-context \{/);
  assert.doesNotMatch(ctxCss, /(^|\s)\.page-chat \./);
  const qcCss = read('host/quickchat/QuickChatWidget.css');
  assert.match(qcCss, /\.qc-context-scrim \{[\s\S]*?background: var\(--drawer-scrim\);/);
  assert.match(qcCss, /\.qc-context-pane \{[\s\S]*?width: 312px;/);
  assert.match(qcCss, /@container qc-drawer \(max-width: 539px\) \{\s*\.qc-context-pane \{\s*width: 248px;/);
});

test('QuickChat session rows offer rename (main + topic rows) and keep delete', () => {
  const sidebar = read('host/quickchat/QuickChatWidget.sidebar.tsx');
  const sessions = read('pages/chat/ChatPage.sessions.tsx');
  assert.match(sidebar, /import \{ ChatPencilIcon, ChatSearchIcon, ChatSparkIcon, ChatTrashIcon \}/);
  assert.equal((sidebar.match(/<ChatPencilIcon \/>/g) ?? []).length, 2);
  assert.equal((sidebar.match(/<ChatTrashIcon \/>/g) ?? []).length, 1);
  assert.match(sidebar, /className="qc-session-actions">\s*<button[\s\S]*?onRenameSession\(mainSession\)/);
  assert.match(sidebar, /onClick=\{\(\) => onRenameSession\(mainSession\)\}/);
  assert.match(sidebar, /onClick=\{\(\) => onRenameSession\(session\)\}/);
  // 无障碍名称与完整页同一写法：「重命名 + 会话标题」
  assert.match(sidebar, /aria-label=\{`\$\{t\.renameSession\} \$\{session\.title\}`\}/);
  assert.match(sessions, /aria-label=\{`\$\{renameLabel\} \$\{displayTitle\}`\}/);

  // 重命名流程同完整页：同一个 RenameSessionDialog、同一个 chatApi.renameSession，成功后刷新列表并提示
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  assert.match(widget, /import \{ RenameSessionDialog \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.sessions'/);
  assert.match(widget, /await chatApi\.renameSession\(target\.id, title\);\s*void refreshSessions\(\);/);
  assert.match(widget, /push\(t\.sessionRenamed, 'success'\)/);
});

test('Wakeup rule write actions live in one shared hook used by both the chat page and the drawer pane', () => {
  const actions = read('pages/chat/ChatPage.actions.ts');
  const chatPage = read('pages/chat/ChatPage.tsx');
  assert.match(actions, /export function useWakeupActions\(deps: WakeupActionDeps\)/);
  for (const name of ['saveWakeup', 'toggleWakeup', 'runWakeupNow', 'deleteWakeup']) {
    assert.match(actions, new RegExp('const ' + name + ' = useCallback\\('), name);
  }
  assert.match(chatPage, /import \{ useChatDataActions, useWakeupActions \} from '\.\/ChatPage\.actions'/);
  assert.match(chatPage, /const \{ saveWakeup, toggleWakeup, runWakeupNow, deleteWakeup, runningWakeupId \} = useWakeupActions\(\{/);
  // 页面里不再有第二份唤醒写操作
  assert.doesNotMatch(chatPage, /chatApi\.(createWakeup|updateWakeup|deleteWakeup|runWakeupNow)\(/);
});

test('QuickChat copy defines the drawer action labels in both languages', () => {
  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  for (const key of ['renameSession', 'sessionRenamed', 'refreshMessages', 'contextPanelOpen', 'contextPanelClose']) {
    // 只数字典条目（带字符串值），不数接口里的类型声明
    assert.equal((copy.match(new RegExp('^\\s+' + key + ': \'', 'gm')) ?? []).length, 2, key);
  }
  assert.match(copy, /refreshMessages: '刷新消息'/);
  assert.match(copy, /refreshMessages: 'Refresh messages'/);
  assert.match(copy, /contextPanelOpen: '展开上下文面板'/);
  assert.match(copy, /contextPanelClose: '收起上下文面板'/);
});

test('QuickChat session rows are keyboard-operable buttons (row itself switches session)', () => {
  const sidebar = read('host/quickchat/QuickChatWidget.sidebar.tsx');
  const sessions = read('pages/chat/ChatPage.sessions.tsx');
  // 两处会话行主体（主会话置顶卡 + 分组行）都是真按钮：键盘 Tab 可达、Enter/Space 可切换，
  // 不允许退回 div onClick（键盘用户无法切换会话）。
  assert.equal(
    (sidebar.match(/<button\s+type="button"\s+className="qc-session-item"/g) ?? []).length,
    2,
    'main + grouped session rows must be native buttons',
  );
  assert.doesNotMatch(sidebar, /<div\s+className="qc-session-item"/);
  // 与完整对话页左栏同一形态（button.session-item）
  assert.match(sessions, /<button\s+className="session-item"\s+type="button"/);
  // 行内动作（重命名 / 删除）仍是独立按钮，未并进行主体
  assert.equal((sidebar.match(/<ChatPencilIcon \/>/g) ?? []).length, 2);
});
