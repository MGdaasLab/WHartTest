import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

/**
 * 对话「被中断之后」的状态要看得见、分得清（切片 G）：
 * - WHTEST-1226：首个输出之前被停止的回合，界面立刻有「对话已暂停」，不只剩用户提问；
 * - WHTEST-1225：快捷对话面板与主对话同口径；
 * - WHTEST-1208：审批续跑流与 sendMessageStream 同一套五态收尾判定，文档卸载不再被误判成用户停止；
 * - WHTEST-1223：记忆面板顶部区块吸顶且与页签栏之间不留缝，只动样式、只用现有 Token。
 *
 * node:test 无法渲染 React，界面分支以源码守卫 + 叶子模块行为（chatMessageList / chatStreamSettlement /
 * chatRefreshRecovery 各自的用例）共同锁定。
 */

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

/** 取出单条 CSS 规则的声明块（从选择器到第一个右花括号）。 */
function cssRule(source: string, selector: string): string {
  const start = source.indexOf(selector + ' {');
  assert.ok(start >= 0, 'css rule must exist: ' + selector);
  return source.slice(start, source.indexOf('}', start) + 1);
}

test('WHTEST-1226：store 在还没有流式消息就被停止时补一条本地「已停止」占位', () => {
  const store = read('pages/chat/ChatStreamStore.ts');
  const sendMessage = store.match(/async sendMessage\(\{[\s\S]*?\n  \}\n/);
  assert.ok(sendMessage, 'ChatStreamStore 必须保留 sendMessage');
  // 用户停止 / 传输中断：有流式消息就标成 stopped，没有就本地补一条——「对话已暂停」才有处可挂。
  assert.match(
    sendMessage[0],
    /streamingMessage: state\.streamingMessage\s*\? \{ \.\.\.state\.streamingMessage, tag: STOPPED_TAG, status: 'stopped' \}\s*: createLocalStoppedReply\(\),/,
  );
  // 占位带停止时刻（与远端 WHTEST-1142 的修复合并后的口径）：页脚时间与真实消息一致。
  assert.match(store, /function createLocalStoppedReply\(\): ChatMessage \{\s*return \{ id: STOPPED_LOCAL_ID, role: 'assistant', time: nowTime\(\), content: '', status: 'stopped', tag: STOPPED_TAG \};/);
  // 占位随后由服务端落盘的真实消息原位替换（既有对齐逻辑）；服务端没落盘时对齐兜底保留这条占位
  // （WHTEST-1142，守卫在 chatUiFixes.test.ts）。
  assert.match(sendMessage[0], /: createLocalStoppedReply\(\),\s*\}\)\);\s*await this\.alignStoppedDetail\(targetId\);/);

  // 主对话页：已停止的空消息不画空气泡、不显示流式光标，暂停提示照常（WHTEST-1142 既有守卫的延伸）。
  const messages = read('pages/chat/ChatPage.messages.tsx');
  assert.match(messages, /const isStopped = message\.status === 'stopped' \|\| message\.tag === '已停止';/);
  assert.match(messages, /!message\.content && \(message\.thinking \|\| isStopped\) \? null/);
  // 流式判定收口在共享的 isMessageStreaming（WHTEST-2645）：stopped 立即退场，不等服务端对齐。
  assert.match(messages, /isMessageStreaming\(streamingMessage, message\.id\)/);
});

test('WHTEST-1225：快捷对话面板对已停止的回复显示「对话已暂停」，中英文案成对、样式只用 Token', () => {
  const messages = read('host/quickchat/QuickChatWidget.messages.tsx');
  // 与主对话同一口径的停止判定；没有正文时不画空气泡。
  assert.match(messages, /const isStopped = !isUser && \(msg\.status === 'stopped' \|\| msg\.tag === '已停止'\);/);
  assert.match(messages, /!msg\.content && \(msg\.thinking \|\| isStopped \|\| stopReasonText\) \? null/);
  // 带 stopReason 显示原因行（上一步已加），否则显示「对话已暂停」；暂停行上还挂被打断回合的「继续生成」。
  assert.match(
    messages,
    /\) : isStopped \? \(\s*(?:\/\/[^\n]*\n\s*)+<div className="qc-msg-paused" role="status">\s*<ChatPausedIcon \/>\s*<span>\{t\.paused\}<\/span>\s*\{showResume && onResumeStopped \? \(/,
  );
  // 已停止的回复不再在底栏重复一个「已停止」标签（与主对话一致）。
  assert.match(messages, /const displayTag = isStopped\s*\? undefined\s*: resolveMessageApprovalTag\(msg, locallyExpiredIds, language\);/);
  assert.match(messages, /import \{ ChatPausedIcon \} from '\.\.\/\.\.\/pages\/chat\/ChatPage\.icons';/);
  // 停止后不再显示打字气泡（sending 已为 false，且已停止的空消息被并入列表）。
  assert.match(messages, /\{sending && !hasStreamOutput \? \(/);

  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  const copyStart = copy.indexOf('export const COPY');
  assert.ok(copyStart > 0, 'copy dictionary must be exported');
  const dictionary = copy.slice(copyStart);
  const enIndex = dictionary.indexOf('  en: {');
  const zh = dictionary.slice(0, enIndex);
  const en = dictionary.slice(enIndex);
  assert.match(zh, /paused: '对话已暂停',/);
  assert.match(en, /paused: 'Conversation paused',/);
  assert.match(copy.slice(0, copyStart), /  paused: string;/);

  // 样式：快捷对话自己的类前缀，不依赖 .page-chat 作用域；颜色一律 Token，不写字面色值。
  const css = read('host/quickchat/QuickChatWidget.css');
  const rule = cssRule(css, '.qc-msg-paused');
  assert.doesNotMatch(rule, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, 'paused note rule must use theme tokens');
  assert.match(rule, /border: 1px dashed var\(--border\);/);
  assert.match(rule, /background: var\(--surface-soft\);/);
  assert.match(rule, /color: var\(--text-2\);/);
  assert.doesNotMatch(css, /\.page-chat \.qc-msg-paused/, 'quick chat note must not depend on the full-page scope');
});

test('被打断回合的「继续生成」：异常收尾保留在途标记，续跑先接回再重发，快捷对话挂按钮', () => {
  const store = read('pages/chat/ChatStreamStore.ts');
  // 非用户主动停止的收尾（观看链路放弃 / 服务端没有这条回合）都走 alignStoppedAfterResume：
  // 在途标记保留——它是「继续生成」的依据；本地没有流式消息时补占位，让暂停提示挂得上。
  const align = store.match(/private async alignStoppedAfterResume\(sessionId: string\): Promise<void> \{[\s\S]*?\n  \}\n/);
  assert.ok(align, 'ChatStreamStore 必须保留 alignStoppedAfterResume');
  assert.doesNotMatch(align[0], /clearInflightTurn\(/, '异常收尾不得清除在途标记');
  assert.match(align[0], /: createLocalStoppedReply\(\),/);
  // reconcile 判定：服务端「已停止」回复或没有回复痕迹（最后一条还是用户提问，部署重启）都按停止收口。
  const reconcile = store.match(/private async reconcileTurnAfterResume\([\s\S]*?\n  \}\n/);
  assert.ok(reconcile, 'ChatStreamStore 必须保留 reconcileTurnAfterResume');
  assert.match(reconcile[0], /\(last && last\.role === 'user'\)/);
  // 续跑入口：先尝试接回仍在跑的原回合，确认没有回合才以原提问重发（避免两条并行回合）。
  const resumeTurn = store.match(/async resumeStoppedTurn\(\{[\s\S]*?\n  \}\n/);
  assert.ok(resumeTurn, 'ChatStreamStore 必须提供 resumeStoppedTurn');
  const resumeBody = resumeTurn[0];
  assert.match(resumeBody, /const attached = await this\.resumeTurn\(sessionId\);/);
  assert.match(resumeBody, /if \(attached\) return;/);
  assert.match(resumeBody, /clearInflightTurn\(this\.accountUserId, sessionId\);\s*await this\.sendMessage\(\{ sessionId, content, options \}\);/);

  // 快捷对话：与完整页同一判定（resolveRefreshRecovery + 在途标记），只挂最后一条 stopped 回复。
  const widget = read('host/quickchat/QuickChatWidget.tsx');
  assert.match(widget, /import \{ readInflightTurn, resolveRefreshRecovery \} from '\.\.\/\.\.\/pages\/chat\/chatRefreshRecovery';/);
  assert.match(widget, /decision\.reason !== 'stopped-reply'/);
  assert.match(widget, /resumeMessageId=\{qcResume\?\.messageId \?\? null\}/);
  assert.match(widget, /chatStreamStore\.resumeStoppedTurn\(\{/);

  const messages = read('host/quickchat/QuickChatWidget.messages.tsx');
  assert.match(messages, /showResume && onResumeStopped \? \(\s*<Button\s+className="qc-msg-paused-resume"/);

  const copy = read('host/quickchat/QuickChatWidget.copy.ts');
  const copyStart = copy.indexOf('export const COPY');
  const dictionary = copy.slice(copyStart);
  const enIndex = dictionary.indexOf('  en: {');
  assert.match(dictionary.slice(0, enIndex), /resume: '继续生成',/);
  assert.match(dictionary.slice(enIndex), /resume: 'Continue generating',/);
  assert.match(copy.slice(0, copyStart), /  resume: string;/);

  // 样式与完整页同一视觉语言，只用 Token。
  const css = read('host/quickchat/QuickChatWidget.css');
  const rule = cssRule(css, '.qc-msg-paused .qc-msg-paused-resume.ant-btn');
  assert.doesNotMatch(rule, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, 'resume button rule must use theme tokens');
  assert.match(rule, /color: var\(--accent\);/);
});

test('WHTEST-1208：审批续跑流接入与 sendMessageStream 相同的五态收尾判定', () => {
  const store = read('pages/chat/ChatStreamStore.ts');
  const resumeApproval = store.match(/async resumeApproval\(\{[\s\S]*?\n  \}\n/);
  assert.ok(resumeApproval, 'ChatStreamStore 必须保留 resumeApproval');
  const body = resumeApproval[0];
  // 读尽与抛错两条路径都经 resolveStreamSettlement，并带入文档卸载状态与「是否已收到输出」。
  assert.equal(body.split('resolveStreamSettlement(').length - 1, 2, '读尽 / 抛错两处都要落定判定');
  assert.match(body, /if \(contentDelta \|\| thinkingDelta\) receivedOutput = true;/);
  assert.match(body, /onToolCall: \(toolCall\) => \{\s*receivedOutput = true;/);
  assert.match(body, /signalAborted: controller\.signal\.aborted,\s*documentUnloading,\s*receivedOutput,/);
  // 卸载时浏览器以 AbortError 中断而 signal 并未 aborted：先让出一个宏任务等 pagehide 落定。
  assert.match(
    body,
    /if \(!controller\.signal\.aborted && isTransportInterruption\(err\)\) \{\s*await new Promise<void>\(\(resolve\) => window\.setTimeout\(resolve, 0\)\);/,
  );
  // 旧的「按 name 兜底判定中止」彻底移除：store 不再引用，接口层也不再导出。
  assert.doesNotMatch(store, /isAbortError\(/);
  assert.doesNotMatch(read('pages/chat/ChatPage.api.ts'), /export function isAbortError\b/);
  // 用户停止 / 传输中断：保留已收到的内容并按「已停止」与服务端对齐；只有真正失败才报错。
  assert.match(
    body,
    /settlement === 'stopped' \|\| settlement === 'interrupted'\) \{[\s\S]{0,700}?await this\.alignStoppedDetail\(sessionId\);/,
  );
  assert.match(body, /settlement === 'failed'\) \{[\s\S]{0,500}?error: describeError\(failure\),/);
  assert.match(body, /settlement === 'failed'\) \{[\s\S]{0,600}?void this\.syncExpiredApproval\(sessionId, requestId\);/);
  // 卸载不改状态（与 sendMessage 一致），不再留下「无论何种收尾都清空流式消息」的兜底。
  assert.doesNotMatch(body, /finally \{/);
});

test('WHTEST-1223：记忆页签顶部区块吸顶、与页签栏之间不留缝，样式只用 Token、对快捷对话上下文面板同样生效', () => {
  const panel = read('pages/chat/ChatPage.context.tsx');
  const sticky = panel.indexOf('<div className="ctx-mem-sticky">');
  const headCard = panel.indexOf('<div className="ctx-mem-head-card">');
  const filters = panel.indexOf('<div className="ctx-filters">');
  const cardStack = panel.indexOf('<div className="ctx-card-stack">');
  assert.ok(sticky > 0, 'memory tab must have the sticky block');
  assert.ok(sticky < headCard && headCard < filters && filters < cardStack, '自动记忆开关 / 操作条与类型筛选都在吸顶块内，卡片列表在块外滚动');
  // 记忆页签的滚动容器带 sticky-head 修饰类：上内边距并进吸顶块的实底里（见下方样式守卫）。
  const stickyScroll = panel.indexOf('<div className="ctx-scroll ctx-scroll--sticky-head">');
  assert.ok(stickyScroll > 0 && stickyScroll < sticky, '记忆页签的滚动容器紧跟在吸顶块之前并带修饰类');

  const css = read('pages/chat/ChatPage.context.css');
  const selector = ':is(.page-chat, .qc-context-pane) .ctx-mem-sticky';
  const rule = cssRule(css, selector);
  assert.match(rule, /position: sticky;/);
  assert.match(rule, /top: 0;/);
  // 实底取 --surface（与 .chat-context 同色）：浅 / 深主题下卡片都不会从吸顶块后透出。
  assert.match(rule, /background: var\(--surface\);/);
  assert.doesNotMatch(rule, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/, 'sticky block must use theme tokens');
  // 复测「靠上一点，顶部缺了一块」：浏览器让 sticky 元素吸在滚动容器的上内边距之下，页签栏与吸顶块之间
  // 露出 14px 的缝。修法是滚动容器不再留上内边距、由吸顶块自己垫（padding: 14px），吸住后紧贴页签栏。
  const stickyScrollRule = cssRule(css, ':is(.page-chat, .qc-context-pane) .ctx-scroll--sticky-head');
  assert.match(stickyScrollRule, /padding-top: 0;/);
  assert.match(rule, /padding: 14px;/);
  // 左右仍用负外边距铺满 .ctx-scroll 的两侧留白，下缘的遮挡内边距用等量负外边距还回去：静止时位置不变。
  assert.match(rule, /margin: 0 -14px -14px;/);
  assert.doesNotMatch(rule, /margin: -14px;/, '上外边距不得再为负：上内边距已并进吸顶块');
  const scroll = cssRule(css, ':is(.page-chat, .qc-context-pane) .ctx-scroll');
  assert.match(scroll, /padding: 14px 14px 22px;/);
  assert.match(scroll, /overflow-y: auto;/);
});
