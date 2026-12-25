import type { StopReasonLabels } from '../../lib/chatStopReason';
import type { Language } from '../ThemeProvider';
import {
  THINKING_LEVEL_LABELS,
  THINKING_LEVEL_LABELS_EN,
} from '../../pages/chat/ChatPage.types';

export interface QuickChatCopy {
  openLabel: string;
  fabTitle: string;
  fabAriaLabel: string;
  fabMoved: string;
  fabMovedLeft: string;
  fabMovedRight: string;
  fabMovedUp: string;
  fabMovedDown: string;
  title: string;
  newChat: string;
  close: string;
  toggleSidebarOpen: string;
  toggleSidebarClose: string;
  searchPlaceholder: string;
  sessionsEmpty: string;
  sessionsNoMatch: string;
  loadingSessions: string;
  inputPlaceholder: string;
  builderPlaceholder: string;
  builderLabel: string;
  builderTitle: string;
  promptDefault: string;
  nodeSelectAria: string;
  nodeNone: string;
  nodeOffline: (id: string) => string;
  nodeMenuTitle: string;
  toolbarAria: string;
  inputAria: string;
  send: string;
  stop: string;
  stopped: string;
  /** 这一轮没有完整结束（用户停止 / 网络断流）时气泡下方的「对话已暂停」。 */
  paused: string;
  /** 被打断回合（在途标记仍在）的续跑入口：以原提问重发一轮。 */
  resume: string;
  /** 自动停止（步数到顶 / 模型中途出错 / 超时）的原因与下一步；入参是清洗过的 stopDetail。 */
  stopReason: StopReasonLabels;
  selectModel: string;
  noModel: string;
  configAria: string;
  model: string;
  reasoningLevel: string;
  selectReasoningLevel: string;
  copy: string;
  copied: string;
  deleteSession: string;
  confirmDelete: string;
  renameSession: string;
  sessionRenamed: string;
  refreshMessages: string;
  contextPanelOpen: string;
  contextPanelClose: string;
  retry: string;
  resizeAria: string;
  earlierGroup: string;
  todayGroup: string;
  mainBadge: string;
  proactiveBadge: string;
  unreadAria: (n: number) => string;
  msgCount: (n: number) => string;
  loadingOlder: string;
  loadOlder: (remaining: number) => string;
  loadOlderRetry: string;
  historyStart: string;
  /** 轮次导轨跨页直达预算耗尽（目标消息仍在更早未加载页）时的 olderError 提示（WHTEST-969 同口径）。 */
  loadUntilTooOld: string;
}

export const COPY: Record<Language, QuickChatCopy> = {
  zh: {
    openLabel: '打开快捷对话',
    fabTitle: '快捷对话',
    fabAriaLabel: '打开快捷对话',
    fabMoved: '快捷对话入口位置已更新',
    fabMovedLeft: '快捷对话入口已向左移动',
    fabMovedRight: '快捷对话入口已向右移动',
    fabMovedUp: '快捷对话入口已向上移动',
    fabMovedDown: '快捷对话入口已向下移动',
    title: '快捷对话',
    newChat: '新对话',
    close: '关闭快捷对话',
    toggleSidebarOpen: '展开会话列表',
    toggleSidebarClose: '收起会话列表',
    searchPlaceholder: '搜索会话',
    sessionsEmpty: '暂无会话',
    sessionsNoMatch: '没有匹配的会话',
    loadingSessions: '加载中…',
    inputPlaceholder: '输入问题…',
    builderPlaceholder: '描述你想开发的插件页面、扩展位或 AI 工具…',
    builderLabel: '插件开发模式',
    builderTitle: '插件开发模式',
    promptDefault: '默认助手',
    nodeSelectAria: '执行节点',
    nodeNone: '智能选择',
    nodeOffline: (id) => `已离线 · ${id}`,
    nodeMenuTitle: '执行节点',
    toolbarAria: '快捷对话工具栏',
    inputAria: '快捷对话输入',
    send: '发送',
    stop: '停止生成',
    stopped: '已停止',
    paused: '对话已暂停',
    resume: '继续生成',
    stopReason: {
      max_iters: (n) =>
        `已达本轮最大步数${n ? `（${n} 步）` : ''}，已自动停止。发送「继续」可接着做；步数不够可在「系统管理 → 模型配置」调高「每轮最大步数」。`,
      timeout: (n) =>
        `本轮超过最长执行时限${n ? `（${n} 秒）` : ''}，已自动停止。发送「继续」可接着做。`,
      error: (detail) =>
        detail ? `本轮因模型调用出错而中断：${detail}` : '本轮因模型调用出错而中断。',
    },
    selectModel: '选择模型',
    noModel: '未配置模型',
    configAria: '模型与推理等级',
    model: '模型',
    reasoningLevel: '推理等级',
    selectReasoningLevel: '选择推理等级',
    copy: '复制',
    copied: '已复制',
    deleteSession: '删除会话',
    confirmDelete: '确认删除',
    renameSession: '重命名',
    sessionRenamed: '已重命名会话',
    refreshMessages: '刷新消息',
    contextPanelOpen: '展开上下文面板',
    contextPanelClose: '收起上下文面板',
    retry: '重试',
    resizeAria: '调整抽屉宽度',
    earlierGroup: '更早',
    todayGroup: '今天',
    mainBadge: '主会话',
    proactiveBadge: '主动推送',
    unreadAria: (n) => `${n} 条主会话未读主动消息`,
    msgCount: (n) => `${n} 条`,
    loadingOlder: '正在加载更早消息…',
    loadOlder: (remaining) => (remaining > 0 ? `加载更早消息（还有 ${remaining} 条）` : '加载更早消息'),
    loadOlderRetry: '更早消息加载失败，点击重试',
    historyStart: '已显示全部历史消息',
    loadUntilTooOld: '目标消息过旧，超出一次跳转的加载范围；请点击历史条继续向上翻页加载',
  },
  en: {
    openLabel: 'Open quick chat',
    fabTitle: 'Quick Chat',
    fabAriaLabel: 'Open quick chat',
    fabMoved: 'Quick chat button repositioned',
    fabMovedLeft: 'Quick chat button moved left',
    fabMovedRight: 'Quick chat button moved right',
    fabMovedUp: 'Quick chat button moved up',
    fabMovedDown: 'Quick chat button moved down',
    title: 'Quick chat',
    newChat: 'New chat',
    close: 'Close quick chat',
    toggleSidebarOpen: 'Show conversations',
    toggleSidebarClose: 'Hide conversations',
    searchPlaceholder: 'Search conversations',
    sessionsEmpty: 'No conversations yet',
    sessionsNoMatch: 'No matching conversations',
    loadingSessions: 'Loading…',
    inputPlaceholder: 'Ask anything…',
    builderPlaceholder: 'Describe the plugin UI, slot, or AI tool to build…',
    builderLabel: 'Plugin Builder',
    builderTitle: 'Plugin Builder',
    promptDefault: 'Default assistant',
    nodeSelectAria: 'Execution node',
    nodeNone: 'Smart select',
    nodeOffline: (id) => `Offline · ${id}`,
    nodeMenuTitle: 'Execution Node',
    toolbarAria: 'Quick chat tools',
    inputAria: 'Quick chat input',
    send: 'Send',
    stop: 'Stop generating',
    stopped: 'Stopped',
    paused: 'Conversation paused',
    resume: 'Continue generating',
    stopReason: {
      max_iters: (n) =>
        `Reached the step limit for this turn${n ? ` (${n} steps)` : ''} and stopped automatically. Send "Continue" to pick up where it left off, or raise "Max steps per turn" under System → Model Config.`,
      timeout: (n) =>
        `This turn exceeded the time limit${n ? ` (${n} s)` : ''} and stopped automatically. Send "Continue" to pick up where it left off.`,
      error: (detail) =>
        detail
          ? `This turn was interrupted by a model error: ${detail}`
          : 'This turn was interrupted by a model error.',
    },
    selectModel: 'Select model',
    noModel: 'No model',
    configAria: 'Model and reasoning effort',
    model: 'Model',
    reasoningLevel: 'Reasoning effort',
    selectReasoningLevel: 'Select reasoning effort',
    copy: 'Copy',
    copied: 'Copied',
    deleteSession: 'Delete conversation',
    confirmDelete: 'Confirm',
    renameSession: 'Rename',
    sessionRenamed: 'Session renamed',
    refreshMessages: 'Refresh messages',
    contextPanelOpen: 'Open context panel',
    contextPanelClose: 'Close context panel',
    retry: 'Retry',
    resizeAria: 'Resize drawer',
    earlierGroup: 'Earlier',
    todayGroup: 'Today',
    mainBadge: 'Main',
    proactiveBadge: 'Proactive',
    unreadAria: (n) => `${n} unread proactive messages in Main Session`,
    msgCount: (n) => `${n} msgs`,
    loadingOlder: 'Loading earlier messages…',
    loadOlder: (remaining) => (remaining > 0 ? `Load earlier messages (${remaining} more)` : 'Load earlier messages'),
    loadOlderRetry: 'Failed to load earlier messages · Retry',
    historyStart: 'Beginning of conversation',
    loadUntilTooOld:
      'The target message is too old to reach within one jump; use the history bar to keep paging upward',
  },
};

/* 思考档位标签：中英文均复用完整对话页统一映射 */
export const THINKING_LEVEL_LABELS_I18N: Record<Language, Record<string, string>> = {
  zh: THINKING_LEVEL_LABELS,
  en: THINKING_LEVEL_LABELS_EN,
};
