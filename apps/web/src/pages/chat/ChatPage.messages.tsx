/**
 * 中栏：消息流。助手回合先渲染统一执行过程（思考 / 工具串行线 / 收起摘要），再以无气泡的 Markdown 正文展示；
 * 复制图标 / 时间 / token 用量 / 状态标签在正文下方的元信息行；用户消息保留气泡；风险提示、草稿预览与生成用例按接口字段渲染。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type React from 'react';
import { Copy } from 'lucide-react';
import { AppCheckMark, AppIcon } from '../../components';
import { useTheme, type Language } from '../../host';
import { useAuth, type AuthUser } from '../../host/AuthProvider';
import { UserAvatar } from '../../host/UserAvatar';
import { resolveStopReasonText, type StopReasonLabels } from '../../lib/chatStopReason';
import { formatTokenUsage } from '../../lib/format';
import type { ChatMessage, ChatSessionDetail, ChatTurnIndexItem } from './ChatPage.types';
import { ChatPausedIcon, ChatSparkIcon } from './ChatPage.icons';
import {
  createSopNameResolver,
  guideFootLabel,
  resolveGuideName,
  visibleToolCalls,
  type GuideSopNameSource,
} from './chatSopGuide';
import { ChatMessageImages } from './ChatImageAttachments';
import { ChatMessageDocuments } from './ChatDocumentAttachments';
import { ChatMarkdown } from './ChatMarkdown';
import { ChatPluginDraftCard, extractDraftPreviews } from './ChatPluginDraftCard';
import { ChatTurnRail } from './ChatTurnRail';
import {
  hasStreamOutput,
  isMessageStreaming,
  mergeStreamingMessage,
  shouldMergeStreamingMessage,
} from './chatMessageList';
import {
  CHAT_MESSAGE_PAGE_SIZE,
  LOAD_OLDER_TOP_THRESHOLD_PX,
  computePrependScrollTop,
  detectPrependedMessages,
} from './chatMessagePagination';
import { buildLiveTurnIndex, resolveActiveTurnId } from './chatTurnRailUtils';
import { ChatActivitySection } from './ChatActivitySection';
import {
  buildTurnDurationMap,
  buildTurnStartMap,
  parseTimestampMs,
  pickLiveTurnStartMs,
} from './chatActivity';
import { ChatFoldableUserText } from './ChatPage.foldableText';
import { ChatToolCallCard, resolveMessageApprovalTag } from './ChatApprovalActions';
import { ChatCallout } from './ChatPage.ui';
import { useStickyBottomScroll } from './useStickyBottomScroll';
import { Button, Tag } from 'antd';


const MESSAGE_TEXT: Record<
  Language,
  {
    regionAria: string;
    proactive: string;
    loadingOlder: string;
    loadOlder: (remaining: number) => string;
    loadOlderRetry: string;
    historyStart: string;
    paused: string;
    resume: string;
    copyMessage: string;
    copiedMessage: string;
    /** 自动停止（步数到顶 / 模型中途出错 / 超时）的原因与下一步；入参是清洗过的 stopDetail。 */
    stopReason: StopReasonLabels;
  }
> = {
  zh: {
    regionAria: '对话消息列表',
    proactive: '主动推送',
    loadingOlder: '正在加载更早消息…',
    loadOlder: (remaining) => (remaining > 0 ? `加载更早消息（还有 ${remaining} 条）` : '加载更早消息'),
    loadOlderRetry: '更早消息加载失败，点击重试',
    historyStart: '已显示全部历史消息',
    paused: '对话已暂停',
    resume: '继续生成',
    copyMessage: '复制消息',
    copiedMessage: '已复制消息',
    stopReason: {
      max_iters: (n) =>
        `已达本轮最大步数${n ? `（${n} 步）` : ''}，已自动停止。发送「继续」可接着做；步数不够可在「系统管理 → 模型配置」调高「每轮最大步数」。`,
      timeout: (n) =>
        `本轮超过最长执行时限${n ? `（${n} 秒）` : ''}，已自动停止。发送「继续」可接着做。`,
      error: (detail) =>
        detail ? `本轮因模型调用出错而中断：${detail}` : '本轮因模型调用出错而中断。',
    },
  },
  en: {
    regionAria: 'Conversation messages',
    proactive: 'Proactive',
    loadingOlder: 'Loading earlier messages…',
    loadOlder: (remaining) => (remaining > 0 ? `Load earlier messages (${remaining} more)` : 'Load earlier messages'),
    loadOlderRetry: 'Failed to load earlier messages · Retry',
    historyStart: 'Beginning of conversation',
    paused: 'Conversation paused',
    resume: 'Continue generating',
    copyMessage: 'Copy message',
    copiedMessage: 'Copied',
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
  },
};

export interface ChatMessagesProps {
  detail: ChatSessionDetail | null;
  loading: boolean;
  error: string | null;
  sending: boolean;
  pendingUser: ChatMessage | null;
  streamingMessage?: ChatMessage | null;
  canChat: boolean;
  pluginBuilderMode?: boolean;
  hasMore?: boolean;
  loadingOlder?: boolean;
  olderError?: string | null;
  totalMessages?: number;
  resolvingApprovalId?: string | null;
  reissuingApprovalId?: string | null;
  onRetry: () => void;
  onLoadOlder?: () => void;
  onLoadUntilMessage?: (targetMessageId: string) => Promise<boolean>;
  onActiveTurnChange?: (turn: ChatTurnIndexItem | null, totalTurns: number) => void;
  onCopy: (message: ChatMessage) => void;
  onStarter: (text: string) => void;
  onAcceptCases: (count: number) => void;
  onResolveApproval?: (requestId: string, decision: 'allow' | 'deny') => void;
  onReinitiateApproval?: (requestId: string) => void;
  /** 当前可用流程列表（宿主已在请求，消息区不再自己拉）：用于解析自动命中的 usedSopId 脚标名称 */
  sops: readonly GuideSopNameSource[];
  /** 刷新中断恢复（WHTEST-994）：可续跑的 stopped 消息 id 与续跑回调。 */
  resumeTargetId?: string | null;
  onResumeStopped?: () => void;
}

const STARTERS: Record<Language, string[]> = {
  zh: [
    '基于当前需求生成 5 条异常场景用例',
    '分析最近失败用例的根因并归类',
    '评审接口用例的入参、状态码与幂等',
  ],
  en: [
    'Generate 5 edge-case test cases from the current requirements',
    'Analyze root causes of recent failed cases and group them',
    'Review API case inputs, status codes, and idempotency',
  ],
};

const PLUGIN_BUILDER_STARTERS: Record<Language, string[]> = {
  zh: [
    '帮我开发一个 JSON 格式化与 Diff 对比插件页面（T2），带本地 KV 历史保存',
    '创建一个仪表盘快捷备忘录扩展卡片（dashboard.card Slot）',
    '开发一个带 T1 Python 后端和 AI 工具的文本正则提取插件',
  ],
  en: [
    'Build a T2 JSON formatter & diff plugin page with KV history storage',
    'Create a dashboard sticky-notes widget mounted in dashboard.card slot',
    'Build a T1 Python plugin with a regex extractor AI tool',
  ],
};

// 导出供快捷对话抽屉（QuickChatWidget.messages）复用：空会话开场推荐与完整页同一组件、同一份中英文案。
export function ChatEmpty({
  onStarter,
  disabled,
  pluginBuilderMode = false,
  language = 'zh',
}: {
  onStarter: (text: string) => void;
  disabled: boolean;
  pluginBuilderMode?: boolean;
  language?: Language;
}) {
  const starters = pluginBuilderMode
    ? (PLUGIN_BUILDER_STARTERS[language] ?? PLUGIN_BUILDER_STARTERS.zh)
    : (STARTERS[language] ?? STARTERS.zh);
  const title = pluginBuilderMode
    ? language === 'en'
      ? 'Plugin Builder ready'
      : '插件开发模式已就绪'
    : language === 'en'
      ? 'No messages yet'
      : '还没有消息';
  const desc = pluginBuilderMode
    ? language === 'en'
      ? 'Describe the plugin UI, host slot, or Python AI tool you want to build.'
      : '描述你想开发的插件页面、扩展卡片或 AI 工具，AI 会自动编写并生成实时预览。'
    : language === 'en'
      ? 'Pick a prompt below or start typing.'
      : '选择一个问题开始，或直接在下方输入。';
  return (
    <div className="chat-empty">
      <span className="chat-empty-icon">
        <ChatSparkIcon />
      </span>
      <span className="chat-empty-title">{title}</span>
      <span className="chat-empty-desc">{desc}</span>
      <div className="chat-starters">
        {starters.map((text) => (
          <Button
            className="chat-starter"
            htmlType="button"
            key={text}
            disabled={disabled}
            onClick={() => onStarter(text)}
          >
            {text}
          </Button>
        ))}
      </div>
    </div>
  );
}

function MessageSkeleton() {
  return (
    <div className="chat-msg-skeleton" aria-hidden="true">
      {[0, 1, 2].map((row) => (
        <div className="chat-msg-skeleton-row" key={row}>
          <span className="skeleton chat-msg-skeleton-avatar" />
          <div className="chat-msg-skeleton-body">
            <span className="skeleton chat-msg-skeleton-meta" />
            <span className="skeleton chat-msg-skeleton-line" />
            <span className="skeleton chat-msg-skeleton-line is-short" />
          </div>
        </div>
      ))}
    </div>
  );
}

function MessageCard({
  message,
  currentUser,
  canChat,
  sending = false,
  streaming = false,
  durationSeconds = null,
  startedAtMs = null,
  isTurnAnchor = false,
  jumpFlashing = false,
  resolvingApprovalId,
  reissuingApprovalId,
  language,
  resolveSopName,
  onCopy,
  onAcceptCases,
  onResolveApproval,
  onReinitiateApproval,
  showResume = false,
  onResumeStopped,
}: {
  message: ChatMessage;
  currentUser?: AuthUser | null;
  canChat: boolean;
  sending?: boolean;
  streaming?: boolean;
  /** 本轮耗时（秒，按用户提问与回复落盘时间戳计算），用于收起摘要的耗时行。 */
  durationSeconds?: number | null;
  /** 流式计时起点（毫秒，用户消息时间戳配对）；非流式消息忽略。 */
  startedAtMs?: number | null;
  isTurnAnchor?: boolean;
  jumpFlashing?: boolean;
  resolvingApprovalId?: string | null;
  reissuingApprovalId?: string | null;
  language: Language;
  /** 把流程 id 解析成展示名（用于自动命中的 usedSopId 脚标） */
  resolveSopName: (sopId: string) => string;
  onCopy: (message: ChatMessage) => void;
  onAcceptCases: (count: number) => void;
  onResolveApproval?: (requestId: string, decision: 'allow' | 'deny') => void;
  onReinitiateApproval?: (requestId: string) => void;
  /** 刷新中断恢复：仅对可续跑的那条 stopped 消息显示「继续生成」。 */
  showResume?: boolean;
  onResumeStopped?: () => void;
}) {
  const isUser = message.role === 'user';
  const isStopped = message.status === 'stopped' || message.tag === '已停止';
  // 角色头像与右上角顶栏同口径（WHTEST-1141）：admin 用固定展示名，其余用角色名（roleName），
  // 保证实心角色配色 / 名字首字与顶栏 UserAvatar 完全一致。
  const roleLabel =
    currentUser?.role === 'admin'
      ? language === 'en'
        ? 'System Admin'
        : '系统管理员'
      : currentUser?.roleName || currentUser?.role || '';
  const cases = message.generatedCases ?? [];
  const toolCalls = visibleToolCalls(message.toolCalls);
  const draftPreviews = !isUser ? extractDraftPreviews(toolCalls) : [];
  const tokenUsage = formatTokenUsage(message.tokens);
  const labels = MESSAGE_TEXT[language] ?? MESSAGE_TEXT.zh;
  const guideName = resolveGuideName(message, resolveSopName);
  const [locallyExpiredIds, setLocallyExpiredIds] = useState<Set<string>>(() => new Set());
  const handleApprovalExpired = useCallback((approvalId: string) => {
    setLocallyExpiredIds((prev) => {
      if (prev.has(approvalId)) return prev;
      const next = new Set(prev);
      next.add(approvalId);
      return next;
    });
  }, []);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    },
    [],
  );
  const handleCopyClick = () => {
    onCopy(message);
    setCopied(true);
    if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
    copyTimerRef.current = window.setTimeout(() => {
      copyTimerRef.current = null;
      setCopied(false);
    }, 1600);
  };
  const displayTag = isStopped ? undefined : resolveMessageApprovalTag(message, locallyExpiredIds, language);
  // 自动停止（步数到顶 / 模型中途出错 / 超时）给出原因与下一步；用户停止与网络断流不带 stopReason，维持「对话已暂停」。
  const stopReasonText = isStopped
    ? resolveStopReasonText(message.stopReason, message.stopDetail, labels.stopReason)
    : null;

  return (
    <article
      id={`chat-msg-${message.id}`}
      data-msg-id={message.id}
      data-turn-anchor={isTurnAnchor ? message.id : undefined}
      tabIndex={-1}
      className={`msg${isUser ? ' msg--user' : ''}${jumpFlashing ? ' msg--jump-flash' : ''}`}
    >
      {isUser ? (
        <UserAvatar
          className="msg-avatar--user-photo"
          size="md"
          userId={currentUser?.id}
          displayName={currentUser?.name}
          email={currentUser?.email}
          avatarUrl={currentUser?.avatarUrl}
          avatarSeed={currentUser?.avatarSeed}
          role={roleLabel}
        />
      ) : (
        <span className="msg-avatar msg-avatar--ai">
          <ChatSparkIcon />
        </span>
      )}
      <div className="msg-body">
        {!isUser && message.proactive ? (
          <div className="msg-proactive-head" title={message.triggerSummary || undefined}>
            <Tag color="processing" className="tag tag--accent">{labels.proactive}</Tag>
            {message.wakeupName ? <span className="msg-proactive-name">{message.wakeupName}</span> : null}
            {message.triggerSummary ? (
              <span className="msg-proactive-meta">{message.triggerSummary}</span>
            ) : null}
          </div>
        ) : null}
        {!isUser && (streaming || message.thinking || toolCalls.length > 0) ? (
          /* 统一执行过程：耗时行常驻（流式实时计时）；流式阶段默认展开过程稿、结束后自动收起；审批卡常显。 */
          <ChatActivitySection
            thinking={message.thinking}
            toolCalls={toolCalls}
            activitySteps={message.activitySteps}
            streaming={streaming}
            hasContent={Boolean(message.content)}
            variant="full"
            language={language}
            durationSeconds={durationSeconds}
            startedAtMs={startedAtMs}
            renderCard={(call, index, cardLayout) => (
              <ChatToolCallCard
                key={`${message.id}-tool-${call.approvalId || call.toolCallId || index}`}
                call={call}
                variant="full"
                layout={cardLayout === 'step' ? 'step' : 'card'}
                language={language}
                sending={sending}
                resolvingApprovalId={resolvingApprovalId}
                reissuingApprovalId={reissuingApprovalId}
                onResolveApproval={onResolveApproval}
                onReinitiateApproval={onReinitiateApproval}
                onApprovalExpired={handleApprovalExpired}
              />
            )}
          />
        ) : null}

        {isUser ? (
          <>
            <ChatMessageDocuments documents={message.documents} language={language} />
            <ChatMessageImages images={message.images} language={language} />
            {/* 用户消息：插件生成的长提示词默认折叠、可展开收起（完整页与快捷对话同一口径）。 */}
            {message.content ? (
              <ChatFoldableUserText text={message.content} bubbleClassName="msg-bubble" />
            ) : null}
          </>
        ) : streaming && !message.content ? null : !message.content && (message.thinking || isStopped) ? null : (
          <div className="msg-bubble msg-bubble--md">
            <ChatMarkdown content={message.content} streaming={streaming} />
          </div>
        )}

        {!isUser && isStopped ? (
          <div
            className="chat-paused-note"
            role="status"
            data-stop-reason={stopReasonText ? message.stopReason : undefined}
          >
            <ChatPausedIcon />
            <span>{stopReasonText ?? labels.paused}</span>
            {showResume && onResumeStopped ? (
              <Button className="chat-paused-resume" htmlType="button" onClick={onResumeStopped}>
                {labels.resume}
              </Button>
            ) : null}
          </div>
        ) : null}

        {message.riskCallout ? <div className="callout callout--warning msg-risk">{message.riskCallout}</div> : null}

        {draftPreviews.length > 0 ? (
          <div className="msg-plugin-drafts">
            {draftPreviews.map((preview) => (
              <ChatPluginDraftCard key={preview.draftId} preview={preview} />
            ))}
          </div>
        ) : null}

        {cases.length > 0 ? (
          <div className="msg-cases">
            {cases.map((item) => (
              <div className="msg-case" key={item.title}>
                <Tag color="processing" className="tag tag--accent">{item.priority || 'P1'}</Tag>
                <div className="msg-case-copy">
                  <strong>{item.title}</strong>
                  {item.scenario ? <span>{item.scenario}</span> : null}
                </div>
              </div>
            ))}
            {canChat ? (
              <Button className="btn btn-sm" htmlType="button" onClick={() => onAcceptCases(cases.length)} size="small">
                写入待评审（{cases.length} 条）
              </Button>
            ) : null}
          </div>
        ) : null}

        <div className="msg-foot">
          {!streaming && message.content ? (
            <Button
              className="chat-copy"
              htmlType="button"
              variant="text"
              color="default"
              title={copied ? labels.copiedMessage : labels.copyMessage}
              aria-label={copied ? labels.copiedMessage : labels.copyMessage}
              icon={copied ? <AppCheckMark /> : <AppIcon icon={Copy} size={14} />}
              onClick={handleCopyClick}
            />
          ) : null}
          {message.time ? <span className="msg-foot-time">{message.time}</span> : null}
          {tokenUsage ? (
            <span className="msg-foot-tokens" title={tokenUsage.title}>
              {tokenUsage.label}
            </span>
          ) : null}
          {guideName ? (
            <span className="msg-foot-mode">{guideFootLabel(guideName, language)}</span>
          ) : null}
          {displayTag ? <Tag color="default" className="tag tag--outline chat-msg-tag">{displayTag}</Tag> : null}
        </div>
      </div>
    </article>
  );
}

function GeneratingMessage({
  language,
  startedAtMs,
  queueAhead = null,
}: {
  language: Language;
  startedAtMs: number | null;
  /** 回合在模型并发闸门外排队时前面还有几个回合（纯前端瞬态字段）；缺省显示默认生成文案。 */
  queueAhead?: number | null;
}) {
  return (
    <article className="msg">
      <span className="msg-avatar msg-avatar--ai">
        <ChatSparkIcon />
      </span>
      <div className="msg-body">
        <ChatActivitySection
          thinking={null}
          toolCalls={[]}
          streaming
          hasContent={false}
          variant="full"
          language={language}
          startedAtMs={startedAtMs}
          queueAhead={queueAhead}
          renderCard={() => null}
        />
      </div>
    </article>
  );
}

export function ChatMessages({
  detail,
  loading,
  error,
  sending,
  pendingUser,
  streamingMessage,
  canChat,
  pluginBuilderMode = false,
  hasMore = false,
  loadingOlder = false,
  olderError = null,
  totalMessages = 0,
  resolvingApprovalId,
  reissuingApprovalId,
  onRetry,
  onLoadOlder,
  onLoadUntilMessage,
  onActiveTurnChange,
  onCopy,
  onStarter,
  onAcceptCases,
  onResolveApproval,
  onReinitiateApproval,
  sops,
  resumeTargetId = null,
  onResumeStopped,
}: ChatMessagesProps) {
  const { language } = useTheme();
  const labels = MESSAGE_TEXT[language] ?? MESSAGE_TEXT.zh;
  const { user: currentUser } = useAuth();
  /* 自动命中的流程只有 id（usedSopId），脚标展示名按宿主传入的流程列表解析；SOP 改名后随之刷新 */
  const resolveSopName = useMemo(() => createSopNameResolver(sops, language), [sops, language]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const messages = detail?.messages ?? [];
  // 正文、思考过程或工具/团队委派事件任一到达即切为流式消息展示，之前保持「生成中」打字反馈。
  const streamHasOutput = hasStreamOutput(streamingMessage);
  const visiblePendingUser =
    pendingUser && !messages.some((message) => message.id === pendingUser.id) ? pendingUser : null;
  // 待落库的用户消息与流式 assistant 消息都并入同一个按 id keyed 的列表（而不是列表外的独立插槽），
  // 用户消息在前、回复在后：流式结束时同 key 原位复用，草稿预览卡与 iframe 不重挂，
  // 避免插件开发完成那一刻预览整帧重载闪动（WHTEST-770）。
  // 首个输出之前被停止的回合（WHTEST-1142 / 1226）没有正文 / 思考 / 工具卡，但带着 stopped 标记：
  // 同样并入这条 status=stopped 的消息，「对话已暂停」才有处可挂（判定收在 shouldMergeStreamingMessage，
  // 与快捷对话面板共用一份）。
  const visibleMessages = useMemo(
    () =>
      mergeStreamingMessage(
        visiblePendingUser ? [...messages, visiblePendingUser] : messages,
        shouldMergeStreamingMessage(streamingMessage) ? streamingMessage : null,
      ),
    [messages, visiblePendingUser, streamingMessage],
  );
  // 每条助手回复的耗时按相邻 user → assistant 时间戳配对（服务端落盘时间，旧消息缺省则不算）。
  const turnDurations = useMemo(() => buildTurnDurationMap(visibleMessages), [visibleMessages]);
  // 流式阶段从本轮开始时间实时计时（优先服务端用户消息时间戳，乐观占位尚无时间戳时由 hook 本地起表）。
  const turnStarts = useMemo(() => buildTurnStartMap(visibleMessages), [visibleMessages]);
  const localTurnStartRef = useRef<number | null>(null);
  useEffect(() => {
    if (!sending) {
      localTurnStartRef.current = null;
      return;
    }
    if (localTurnStartRef.current === null) localTurnStartRef.current = Date.now();
  }, [sending]);
  const liveTurnStartMs = useMemo(() => {
    // 起表锚点取服务端时间戳与本地点击时刻的较早者：服务端注册被拖慢时显示秒数不得回跳（WHTEST-2645）。
    const localMs = localTurnStartRef.current;
    if (streamingMessage) {
      const paired = turnStarts.get(streamingMessage.id);
      if (paired !== undefined) return pickLiveTurnStartMs(paired, localMs);
    }
    if (visiblePendingUser) {
      return pickLiveTurnStartMs(parseTimestampMs(visiblePendingUser.timestamp), localMs);
    }
    for (let i = visibleMessages.length - 1; i >= 0; i -= 1) {
      if (visibleMessages[i].role === 'user') {
        return pickLiveTurnStartMs(parseTimestampMs(visibleMessages[i].timestamp), localMs);
      }
    }
    return localMs;
  }, [streamingMessage, turnStarts, visiblePendingUser, visibleMessages]);
  const messageCount = visibleMessages.length;
  const firstMessageId = visibleMessages[0]?.id ?? null;
  const remainingOlderCount = Math.max(0, totalMessages - messages.length);

  // 左侧轮次导轨：合并服务端全量 turnIndex 与进行中的提问/流式回复，支持跨页直达。
  const { items: railTurns, totalTurns } = useMemo(
    () => buildLiveTurnIndex(detail, visiblePendingUser, streamHasOutput ? streamingMessage ?? null : null),
    [detail, visiblePendingUser, streamHasOutput, streamingMessage],
  );
  const turnAnchorIdSet = useMemo(() => new Set(railTurns.map((item) => item.id)), [railTurns]);
  const loadedMessageIds = useMemo(
    () => new Set(visibleMessages.map((msg) => msg.id)),
    [visibleMessages],
  );

  // 流式输出期间一旦用户有上滑意图立即解除吸底（滚轮/触摸/键盘/拖动滚动条），
  // 屏蔽程序化置底的异步 scroll 竞态；仅切换会话、发起新一轮提问或手动滚回底部时恢复跟随。
  const { handlers: scrollHandlers, pinIfSticky, forcePin, releaseSticky } =
    useStickyBottomScroll(scrollRef);
  const prevSendingRef = useRef(sending);
  const prevSessionIdRef = useRef<string | null>(detail?.id ?? null);
  const prevFirstIdRef = useRef<string | null>(firstMessageId);
  const prevScrollMetricsRef = useRef<{ scrollTop: number; scrollHeight: number }>({
    scrollTop: 0,
    scrollHeight: 0,
  });
  const suppressAutoLoadRef = useRef(false);
  const suppressTimerRef = useRef<number | null>(null);
  const activeRafRef = useRef<number | null>(null);
  const pendingJumpIdRef = useRef<string | null>(null);
  const jumpSeqRef = useRef(0);
  const flashTimerRef = useRef<number | null>(null);

  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [jumpingTurnId, setJumpingTurnId] = useState<string | null>(null);
  const [jumpFlashId, setJumpFlashId] = useState<string | null>(null);

  const armAutoLoadSuppress = useCallback((durationMs: number) => {
    suppressAutoLoadRef.current = true;
    if (suppressTimerRef.current !== null) {
      window.clearTimeout(suppressTimerRef.current);
    }
    suppressTimerRef.current = window.setTimeout(() => {
      suppressTimerRef.current = null;
      suppressAutoLoadRef.current = false;
    }, durationMs);
  }, []);

  const triggerJumpFlash = useCallback((msgId: string) => {
    setJumpFlashId(null);
    if (flashTimerRef.current !== null) {
      window.clearTimeout(flashTimerRef.current);
    }
    window.requestAnimationFrame(() => {
      setJumpFlashId(msgId);
      flashTimerRef.current = window.setTimeout(() => {
        flashTimerRef.current = null;
        setJumpFlashId((prev) => (prev === msgId ? null : prev));
      }, 1350);
    });
  }, []);

  const scrollToLoadedMessage = useCallback(
    (msgId: string) => {
      const container = scrollRef.current;
      if (!container) return false;
      const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(msgId) : msgId;
      const target = container.querySelector<HTMLElement>(`[data-msg-id="${escaped}"]`);
      if (!target) return false;
      releaseSticky();
      armAutoLoadSuppress(520);
      const reducedMotion =
        typeof window !== 'undefined' &&
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      const containerRect = container.getBoundingClientRect();
      const targetRect = target.getBoundingClientRect();
      const nextScrollTop = Math.max(0, container.scrollTop + (targetRect.top - containerRect.top) - 20);
      if (typeof container.scrollTo === 'function') {
        container.scrollTo({ top: nextScrollTop, behavior: reducedMotion ? 'auto' : 'smooth' });
      } else {
        container.scrollTop = nextScrollTop;
      }
      try {
        target.focus({ preventScroll: true });
      } catch {
        /* ignore */
      }
      setActiveTurnId(msgId);
      triggerJumpFlash(msgId);
      return true;
    },
    [armAutoLoadSuppress, releaseSticky, triggerJumpFlash],
  );

  const syncActiveTurn = useCallback(() => {
    const el = scrollRef.current;
    if (!el || railTurns.length === 0) {
      setActiveTurnId(null);
      return;
    }
    const atBottom = el.scrollHeight - el.clientHeight - el.scrollTop <= 24;
    if (atBottom) {
      const lastId = railTurns[railTurns.length - 1]?.id ?? null;
      setActiveTurnId((prev) => (prev === lastId ? prev : lastId));
      return;
    }
    const containerRect = el.getBoundingClientRect();
    const nodes = el.querySelectorAll<HTMLElement>('[data-turn-anchor]');
    const entries: { id: string; top: number; bottom: number }[] = [];
    nodes.forEach((node) => {
      const id = node.dataset.turnAnchor;
      if (!id) return;
      const rect = node.getBoundingClientRect();
      entries.push({ id, top: rect.top, bottom: rect.bottom });
    });
    const nextId = resolveActiveTurnId(
      railTurns,
      entries,
      containerRect.top,
      containerRect.height,
      false,
    );
    setActiveTurnId((prev) => (prev === nextId ? prev : nextId));
  }, [railTurns]);

  const scheduleSyncActiveTurn = useCallback(() => {
    if (activeRafRef.current !== null) return;
    activeRafRef.current = window.requestAnimationFrame(() => {
      activeRafRef.current = null;
      syncActiveTurn();
    });
  }, [syncActiveTurn]);
  const scheduleSyncActiveTurnRef = useRef(scheduleSyncActiveTurn);
  scheduleSyncActiveTurnRef.current = scheduleSyncActiveTurn;

  useEffect(
    () => () => {
      if (suppressTimerRef.current !== null) window.clearTimeout(suppressTimerRef.current);
      if (activeRafRef.current !== null) window.cancelAnimationFrame(activeRafRef.current);
      if (flashTimerRef.current !== null) window.clearTimeout(flashTimerRef.current);
    },
    [],
  );

  const handleSelectTurn = useCallback(
    (turn: ChatTurnIndexItem) => {
      if (loadedMessageIds.has(turn.id)) {
        pendingJumpIdRef.current = null;
        setJumpingTurnId(null);
        scrollToLoadedMessage(turn.id);
        return;
      }
      if (!onLoadUntilMessage) return;
      releaseSticky();
      const seq = ++jumpSeqRef.current;
      pendingJumpIdRef.current = turn.id;
      setJumpingTurnId(turn.id);
      void onLoadUntilMessage(turn.id).then((found) => {
        if (seq !== jumpSeqRef.current) return;
        setJumpingTurnId((prev) => (prev === turn.id ? null : prev));
        if (!found && pendingJumpIdRef.current === turn.id) {
          pendingJumpIdRef.current = null;
        }
      });
    },
    [loadedMessageIds, onLoadUntilMessage, releaseSticky, scrollToLoadedMessage],
  );

  const handleScroll = useCallback<React.UIEventHandler<HTMLDivElement>>(
    (event) => {
      scrollHandlers.onScroll(event);
      const el = scrollRef.current ?? event.currentTarget;
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
      scheduleSyncActiveTurn();
      if (suppressAutoLoadRef.current) {
        return;
      }
      if (
        hasMore &&
        !loadingOlder &&
        !loading &&
        onLoadOlder &&
        el.scrollHeight > el.clientHeight &&
        el.scrollTop <= LOAD_OLDER_TOP_THRESHOLD_PX
      ) {
        onLoadOlder();
      }
    },
    [scrollHandlers, scheduleSyncActiveTurn, hasMore, loadingOlder, loading, onLoadOlder],
  );

  // 仅在真正切换会话 id 时重置跳转状态并强制吸底，绝不依赖随消息更新变化的回调引用。
  useLayoutEffect(() => {
    const el = scrollRef.current;
    prevSessionIdRef.current = detail?.id ?? null;
    prevFirstIdRef.current = firstMessageId;
    jumpSeqRef.current += 1;
    pendingJumpIdRef.current = null;
    setJumpingTurnId(null);
    setJumpFlashId(null);
    forcePin();
    if (el) {
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
    }
    scheduleSyncActiveTurnRef.current();
  }, [detail?.id, forcePin]);

  useLayoutEffect(() => {
    const justStartedSending = sending && !prevSendingRef.current;
    prevSendingRef.current = sending;
    if (justStartedSending) {
      pendingJumpIdRef.current = null;
      forcePin();
      scheduleSyncActiveTurnRef.current();
    }
  }, [sending, forcePin]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    const sameSession = prevSessionIdRef.current === (detail?.id ?? null);
    const pendingJump = pendingJumpIdRef.current;

    if (sameSession && pendingJump && loadedMessageIds.has(pendingJump)) {
      pendingJumpIdRef.current = null;
      setJumpingTurnId((prev) => (prev === pendingJump ? null : prev));
      scrollToLoadedMessage(pendingJump);
    } else {
      const didPrepend = sameSession && detectPrependedMessages(prevFirstIdRef.current, visibleMessages);
      if (didPrepend && el) {
        armAutoLoadSuppress(180);
        el.scrollTop = computePrependScrollTop(
          prevScrollMetricsRef.current.scrollTop,
          prevScrollMetricsRef.current.scrollHeight,
          el.scrollHeight,
        );
      } else {
        pinIfSticky();
      }
    }

    prevSessionIdRef.current = detail?.id ?? null;
    prevFirstIdRef.current = firstMessageId;
    if (el) {
      prevScrollMetricsRef.current = {
        scrollTop: el.scrollTop,
        scrollHeight: el.scrollHeight,
      };
    }
    scheduleSyncActiveTurn();
  }, [
    detail?.id,
    firstMessageId,
    messageCount,
    sending,
    loadingOlder,
    visiblePendingUser?.id,
    streamingMessage?.content,
    streamingMessage?.thinking,
    streamingMessage?.toolCalls?.length,
    loadedMessageIds,
    armAutoLoadSuppress,
    scrollToLoadedMessage,
    pinIfSticky,
    scheduleSyncActiveTurn,
    visibleMessages,
  ]);

  // 借助 IntersectionObserver 在消息高度变动（折叠思考块、图片加载）时同步激活轮次。
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof IntersectionObserver === 'undefined' || railTurns.length < 2) return undefined;
    const observer = new IntersectionObserver(() => {
      scheduleSyncActiveTurn();
    }, { root: el, threshold: [0, 0.25] });
    el.querySelectorAll<HTMLElement>('[data-turn-anchor]').forEach((node) => observer.observe(node));
    return () => observer.disconnect();
  }, [detail?.id, messageCount, railTurns.length, scheduleSyncActiveTurn]);

  // 将当前高亮小点（或最新一轮）同步给上层顶栏，使主会话标题随滚动与点击小点实时变化。
  const onActiveTurnChangeRef = useRef(onActiveTurnChange);
  onActiveTurnChangeRef.current = onActiveTurnChange;
  const resolvedActiveTurn = useMemo(() => {
    if (railTurns.length === 0) return null;
    if (activeTurnId) {
      const matched = railTurns.find((item) => item.id === activeTurnId);
      if (matched) return matched;
    }
    return railTurns[railTurns.length - 1] ?? null;
  }, [railTurns, activeTurnId]);

  useEffect(() => {
    onActiveTurnChangeRef.current?.(resolvedActiveTurn, totalTurns);
  }, [detail?.id, resolvedActiveTurn, totalTurns]);

  const showHistoryBar =
    messageCount > 0 && (hasMore || loadingOlder || Boolean(olderError) || totalMessages > CHAT_MESSAGE_PAGE_SIZE);

  return (
    <div className={pluginBuilderMode ? 'chat-stage chat-stage--builder' : 'chat-stage'}>
      <ChatTurnRail
        turns={railTurns}
        totalTurns={totalTurns}
        activeTurnId={activeTurnId}
        loadedMessageIds={loadedMessageIds}
        jumpingTurnId={jumpingTurnId}
        language={language}
        onSelectTurn={handleSelectTurn}
      />

      <div
        className="chat-scroll"
        ref={scrollRef}
        role="region"
        aria-label={labels.regionAria}
        tabIndex={0}
        {...scrollHandlers}
        onScroll={handleScroll}
      >
        {error ? (
          <ChatCallout title="消息加载失败" detail={error} actionLabel="重试" onAction={onRetry} />
        ) : null}

        {loading && messageCount === 0 && !error ? <MessageSkeleton /> : null}

        {!loading && !error && messageCount === 0 && !visiblePendingUser && !streamingMessage ? (
          <ChatEmpty
            onStarter={onStarter}
            disabled={sending}
            pluginBuilderMode={pluginBuilderMode}
            language={language}
          />
        ) : null}

        {showHistoryBar ? (
          <div className="chat-history-bar" aria-live="polite">
            {loadingOlder ? (
              <span className="chat-history-note">{labels.loadingOlder}</span>
            ) : olderError && onLoadOlder ? (
              <Button
                className="chat-history-btn chat-history-btn--error"
                htmlType="button"
                onClick={onLoadOlder}
              >
                {labels.loadOlderRetry}
              </Button>
            ) : hasMore && onLoadOlder ? (
              <Button className="chat-history-btn" htmlType="button" onClick={onLoadOlder}>
                {labels.loadOlder(remainingOlderCount)}
              </Button>
            ) : (
              <span className="chat-history-note">{labels.historyStart}</span>
            )}
          </div>
        ) : null}

        {visibleMessages.map((message) => {
          const isStreaming = Boolean(
            streamHasOutput && isMessageStreaming(streamingMessage, message.id),
          );
          return (
            <MessageCard
              key={message.id}
              message={message}
              currentUser={currentUser}
              canChat={isStreaming ? false : canChat}
              sending={sending}
              streaming={isStreaming}
              durationSeconds={turnDurations.get(message.id) ?? null}
              startedAtMs={isStreaming ? liveTurnStartMs : null}
              isTurnAnchor={turnAnchorIdSet.has(message.id)}
              jumpFlashing={jumpFlashId === message.id}
              resolvingApprovalId={resolvingApprovalId}
              reissuingApprovalId={reissuingApprovalId}
              language={language}
              resolveSopName={resolveSopName}
              onCopy={onCopy}
              onAcceptCases={onAcceptCases}
              onResolveApproval={onResolveApproval}
              onReinitiateApproval={onReinitiateApproval}
              showResume={Boolean(resumeTargetId && message.id === resumeTargetId)}
              onResumeStopped={onResumeStopped}
            />
          );
        })}

        {sending && !streamHasOutput ? (
          <GeneratingMessage
            language={language}
            startedAtMs={liveTurnStartMs}
            queueAhead={streamingMessage?.queueAhead ?? null}
          />
        ) : null}
      </div>
    </div>
  );
}
