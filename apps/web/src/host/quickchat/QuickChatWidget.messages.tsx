/**
 * 快捷对话抽屉的消息流：消息行结构与完整对话页同一口径（执行过程 / 无气泡的 AI 回复 / 用户气泡 / 审批卡 / 草稿卡）；
 * 空会话复用完整页的 ChatEmpty 开场推荐；左侧轮次导航轨道复用完整页的 ChatTurnRail
 * （同一组件、同一套 buildLiveTurnIndex / resolveActiveTurnId 纯逻辑与同一份 TURN_RAIL_COPY 文案）。
 */
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type React from 'react';
import { Copy } from 'lucide-react';
import { AppCheckMark, AppIcon } from '../../components';
import type { Language } from '../ThemeProvider';
import { resolveStopReasonText } from '../../lib/chatStopReason';
import { formatTokenUsage } from '../../lib/format';
import { ChatToolCallCard, resolveMessageApprovalTag } from '../../pages/chat/ChatApprovalActions';
import { ChatActivitySection } from '../../pages/chat/ChatActivitySection';
import { ChatMessageImages } from '../../pages/chat/ChatImageAttachments';
import { ChatMessageDocuments } from '../../pages/chat/ChatDocumentAttachments';
import { ChatMarkdown } from '../../pages/chat/ChatMarkdown';
import { ChatTurnRail } from '../../pages/chat/ChatTurnRail';
import { ChatEmpty } from '../../pages/chat/ChatPage.messages';
import type {
  ChatMessage,
  ChatSessionDetail,
  ChatTurnIndexItem,
} from '../../pages/chat/ChatPage.types';
import { ChatPluginDraftCard, extractDraftPreviews } from '../../pages/chat/ChatPluginDraftCard';
import { ChatPausedIcon } from '../../pages/chat/ChatPage.icons';
import { ChatFoldableUserText } from '../../pages/chat/ChatPage.foldableText';
import {
  buildTurnDurationMap,
  buildTurnStartMap,
  parseTimestampMs,
  pickLiveTurnStartMs,
} from '../../pages/chat/chatActivity';
import { CHAT_MESSAGE_PAGE_SIZE } from '../../pages/chat/chatMessagePagination';
import { isMessageStreaming } from '../../pages/chat/chatMessageList';
import { guideFootLabel, resolveGuideName, visibleToolCalls } from '../../pages/chat/chatSopGuide';
import { buildLiveTurnIndex, resolveActiveTurnId } from '../../pages/chat/chatTurnRailUtils';
import type { StickyBottomScrollHandlers } from '../../pages/chat/useStickyBottomScroll';
import type { QuickChatCopy } from './QuickChatWidget.copy';
import { Button } from 'antd';

function QuickChatMessageRow({
  msg,
  streaming,
  durationSeconds = null,
  startedAtMs = null,
  language,
  t,
  sending,
  isTurnAnchor = false,
  jumpFlashing = false,
  resolvingApprovalId,
  reissuingApprovalId,
  copiedMsgId,
  locallyExpiredIds,
  resolveSopName,
  onResolveApproval,
  onReissueApproval,
  onApprovalExpired,
  onCopyMessage,
  showResume = false,
  onResumeStopped,
}: {
  msg: ChatMessage;
  streaming: boolean;
  /** 本轮耗时（秒，按用户提问与回复落盘时间戳计算），用于收起摘要的耗时行。 */
  durationSeconds?: number | null;
  /** 流式计时起点（毫秒，用户消息时间戳配对）；非流式消息忽略。 */
  startedAtMs?: number | null;
  language: Language;
  t: QuickChatCopy;
  /** 把流程 id 解析成展示名（与完整对话页同一解析器，用于自动命中的 usedSopId 脚标） */
  resolveSopName: (sopId: string) => string;
  sending: boolean;
  /** 该行是左侧轮次轨道的锚点行（用户提问或主动推送的首条消息）：跳转与激活高亮都落在它身上 */
  isTurnAnchor?: boolean;
  /** 点圆点跳转到该轮次时的短促闪烁提示（与完整对话页 msg--jump-flash 同一组动画） */
  jumpFlashing?: boolean;
  resolvingApprovalId: string | null;
  reissuingApprovalId: string | null;
  copiedMsgId: string | null;
  locallyExpiredIds: Set<string>;
  /** 调用方不给裁决回调时为 undefined：卡片不渲染「允许执行 / 拒绝」（显隐口径见 canDecideInChatApproval，WHTEST-1270）。 */
  onResolveApproval?: (requestId: string, decision: 'allow' | 'deny') => void;
  onReissueApproval?: (requestId: string) => void;
  onApprovalExpired: (approvalId: string) => void;
  onCopyMessage: (msg: ChatMessage) => void;
  /** 被打断回合的「继续生成」只给最后一条不带 stopReason 的 stopped 回复（判定收在宿主的 qcResume）。 */
  showResume?: boolean;
  onResumeStopped?: () => void;
}) {
  const isUser = msg.role === 'user';
  // 与完整对话页同一口径：这一轮没有完整结束（用户点了停止 / 网络断流 / 被自动停止）。
  const isStopped = !isUser && (msg.status === 'stopped' || msg.tag === '已停止');
  // 旧硬流程的步骤卡片（kind=sop_step）不再渲染；普通工具卡与子智能体卡照常展示
  const toolCalls = visibleToolCalls(msg.toolCalls);
  const draftPreviews = isUser ? [] : extractDraftPreviews(toolCalls);
  const tokenUsage = formatTokenUsage(msg.tokens);
  const guideName = resolveGuideName(msg, resolveSopName);
  // 自动停止（步数到顶 / 模型中途出错 / 超时）在气泡下方给出原因与下一步；
  // 用户停止与网络断流不带 stopReason，改显示「对话已暂停」。
  const stopReasonText = isUser
    ? null
    : resolveStopReasonText(msg.stopReason, msg.stopDetail, t.stopReason);

  return (
    <div
      className={`qc-msg qc-msg--${msg.role}${jumpFlashing ? ' qc-msg--jump-flash' : ''}`}
      data-turn-anchor={isTurnAnchor ? msg.id : undefined}
      tabIndex={isTurnAnchor ? -1 : undefined}
    >
      {!isUser && msg.proactive ? (
        <div className="qc-msg-proactive" title={msg.triggerSummary || undefined}>
          <span className="tag tag--accent">{t.proactiveBadge}</span>
          {msg.wakeupName ? <span className="qc-msg-proactive-name">{msg.wakeupName}</span> : null}
        </div>
      ) : null}
      {!isUser && (streaming || msg.thinking || toolCalls.length > 0) ? (
        /* 统一执行过程：与完整对话页同一组件、同一口径；流式阶段默认展开过程稿，耗时常驻计时，审批卡常显。 */
        <ChatActivitySection
          thinking={msg.thinking}
          toolCalls={toolCalls}
          activitySteps={msg.activitySteps}
          streaming={streaming}
          hasContent={Boolean(msg.content)}
          variant="quick"
          language={language}
          durationSeconds={durationSeconds}
          startedAtMs={startedAtMs}
          renderCard={(call, idx, cardLayout) => (
            <ChatToolCallCard
              key={`${msg.id}-tool-${call.approvalId || call.toolCallId || idx}`}
              call={call}
              variant="quick"
              layout={cardLayout === 'step' ? 'step' : 'card'}
              language={language}
              sending={sending}
              resolvingApprovalId={resolvingApprovalId}
              reissuingApprovalId={reissuingApprovalId}
              onResolveApproval={onResolveApproval}
              onReinitiateApproval={onReissueApproval}
              onApprovalExpired={onApprovalExpired}
            />
          )}
        />
      ) : null}

      {isUser ? (
        <>
          <ChatMessageDocuments documents={msg.documents} language={language} compact />
          <ChatMessageImages images={msg.images} language={language} compact />
          {/* 用户消息：插件生成的长提示词默认折叠、可展开收起（与完整对话页同一口径）。 */}
          {msg.content ? (
            <ChatFoldableUserText
              text={msg.content}
              bubbleClassName="qc-msg-bubble"
              wrapClassName="qc-msg-fold"
            />
          ) : null}
        </>
      ) : streaming && !msg.content ? null : !msg.content && (msg.thinking || isStopped || stopReasonText) ? null : (
        <div className="qc-msg-bubble">
          <ChatMarkdown content={msg.content} streaming={streaming} />
        </div>
      )}

      {stopReasonText ? (
        <div className="qc-msg-stop" data-stop-reason={msg.stopReason}>
          {stopReasonText}
        </div>
      ) : isStopped ? (
        // 首个输出之前被停止的回合没有气泡也没有原因行：靠这一行让用户知道是「已暂停」而不是没答（WHTEST-1225）。
        // 「继续生成」只挂在被打断的最后一条回复上（在途标记判定，见宿主 qcResume），以原提问重发一轮。
        <div className="qc-msg-paused" role="status">
          <ChatPausedIcon />
          <span>{t.paused}</span>
          {showResume && onResumeStopped ? (
            <Button
              className="qc-msg-paused-resume"
              htmlType="button"
              onClick={onResumeStopped}
              title={t.resume}
              aria-label={t.resume}
            >
              {t.resume}
            </Button>
          ) : null}
        </div>
      ) : null}

      {draftPreviews.length > 0 ? (
        <div className="qc-msg-drafts">
          {draftPreviews.map((preview) => (
            <ChatPluginDraftCard key={`${msg.id}-draft-${preview.draftId}`} preview={preview} />
          ))}
        </div>
      ) : null}

      {!streaming ? (
        <div className="qc-msg-foot">
          {msg.content ? (
            <Button
              className="qc-msg-copy"
              onClick={() => onCopyMessage(msg)}
              variant="text"
              color="default"
              title={copiedMsgId === msg.id ? t.copied : t.copy}
              aria-label={copiedMsgId === msg.id ? t.copied : t.copy}
              icon={copiedMsgId === msg.id ? <AppCheckMark /> : <AppIcon icon={Copy} size={14} />}
            />
          ) : null}
          {msg.time ? <span>{msg.time}</span> : null}
          {tokenUsage ? <span title={tokenUsage.title}>{tokenUsage.label}</span> : null}
          {guideName ? (
            <span className="qc-msg-mode">{guideFootLabel(guideName, language)}</span>
          ) : null}
          {(() => {
            // 已停止的回复由「对话已暂停」一行表达，不再在底栏重复一个「已停止」标签。
            const displayTag = isStopped
              ? undefined
              : resolveMessageApprovalTag(msg, locallyExpiredIds, language);
            return displayTag ? <span className="tag tag--outline qc-msg-tag">{displayTag}</span> : null;
          })()}
        </div>
      ) : null}
    </div>
  );
}

export function QuickChatMessageList({
  scrollRef,
  scrollHandlers,
  releaseSticky,
  activeSessionId,
  detail,
  detailError,
  sendError,
  detailLoading,
  hasMore = false,
  loadingOlder = false,
  olderError = null,
  totalMessages = 0,
  renderedMessages,
  visiblePendingUser,
  hasStreamOutput,
  streamingMessage,
  sending,
  language,
  t,
  pluginBuilderMode = false,
  resolveSopName,
  resolvingApprovalId,
  reissuingApprovalId,
  copiedMsgId,
  locallyExpiredIds,
  onRetryDetail,
  onLoadOlder,
  onLoadUntilMessage,
  onStarter,
  onResolveApproval,
  onReissueApproval,
  onApprovalExpired,
  onCopyMessage,
  resumeMessageId = null,
  onResumeStopped,
}: {
  scrollRef: React.RefObject<HTMLDivElement>;
  scrollHandlers: StickyBottomScrollHandlers;
  /** 跳转前解除吸底（与完整对话页 scrollToLoadedMessage 同一口径） */
  releaseSticky: () => void;
  activeSessionId: string | null;
  /** 当前会话详情（含服务端全量 turnIndex / totalTurns 快照）：轮次轨道的单一数据源 */
  detail: ChatSessionDetail | null;
  detailError: string | null;
  sendError: string | null;
  detailLoading: boolean;
  hasMore?: boolean;
  loadingOlder?: boolean;
  olderError?: string | null;
  totalMessages?: number;
  renderedMessages: readonly ChatMessage[];
  visiblePendingUser: ChatMessage | null;
  hasStreamOutput: boolean;
  streamingMessage: ChatMessage | null;
  sending: boolean;
  language: Language;
  t: QuickChatCopy;
  /** 插件工坊模式下空会话展示插件开发开场推荐（与完整对话页 ChatEmpty 同一口径） */
  pluginBuilderMode?: boolean;
  resolveSopName: (sopId: string) => string;
  resolvingApprovalId: string | null;
  reissuingApprovalId: string | null;
  copiedMsgId: string | null;
  locallyExpiredIds: Set<string>;
  onRetryDetail: (sessionId: string) => void;
  onLoadOlder?: () => void;
  /** 跨页轮次跳转：目标消息在更早未加载页时按 before_id + until_id 连续拉取（与完整对话页同一服务端契约） */
  onLoadUntilMessage?: (targetMessageId: string) => Promise<boolean>;
  /** 空会话开场推荐点击后直接走抽屉现有发送链路（与完整对话页 onStarter 同一接法） */
  onStarter: (text: string) => void;
  /** 调用方不给裁决回调时为 undefined：卡片不渲染「允许执行 / 拒绝」（显隐口径见 canDecideInChatApproval，WHTEST-1270）。 */
  onResolveApproval?: (requestId: string, decision: 'allow' | 'deny') => void;
  /** 同上：调用方不给裁决回调时为 undefined。 */
  onReissueApproval?: (requestId: string) => void;
  onApprovalExpired: (approvalId: string) => void;
  onCopyMessage: (msg: ChatMessage) => void;
  /** 被打断回合的「继续生成」挂在这条消息上（最后一条不带 stopReason 的 stopped 回复）。 */
  resumeMessageId?: string | null;
  onResumeStopped?: () => void;
}) {
  const remainingOlderCount = Math.max(0, totalMessages - renderedMessages.length);
  const showHistoryBar =
    renderedMessages.length > 0 &&
    (hasMore || loadingOlder || Boolean(olderError) || totalMessages > CHAT_MESSAGE_PAGE_SIZE);

  // ---------------- 左侧轮次导航轨道（与完整对话页 ChatPage.messages 同一套接线） ----------------
  // 合并服务端全量 turnIndex 与进行中的提问 / 流式回复，支持跨页直达；
  // 抽屉 detail 与完整页同构（ChatSessionDetail），无需任何数据形状适配。
  const { items: railTurns, totalTurns } = useMemo(
    () =>
      buildLiveTurnIndex(detail, visiblePendingUser, hasStreamOutput ? streamingMessage : null),
    [detail, visiblePendingUser, hasStreamOutput, streamingMessage],
  );
  const turnAnchorIdSet = useMemo(() => new Set(railTurns.map((item) => item.id)), [railTurns]);
  const loadedMessageIds = useMemo(
    () => new Set(renderedMessages.map((msg) => msg.id)),
    [renderedMessages],
  );
  // 与完整对话页同一口径：按相邻 user → assistant 时间戳计算本轮耗时。
  const turnDurations = useMemo(() => buildTurnDurationMap(renderedMessages), [renderedMessages]);
  const turnStarts = useMemo(() => buildTurnStartMap(renderedMessages), [renderedMessages]);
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
    for (let i = renderedMessages.length - 1; i >= 0; i -= 1) {
      if (renderedMessages[i].role === 'user') {
        return pickLiveTurnStartMs(parseTimestampMs(renderedMessages[i].timestamp), localMs);
      }
    }
    return localMs;
  }, [streamingMessage, turnStarts, visiblePendingUser, renderedMessages]);

  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [jumpingTurnId, setJumpingTurnId] = useState<string | null>(null);
  const [jumpFlashId, setJumpFlashId] = useState<string | null>(null);
  const activeRafRef = useRef<number | null>(null);
  const flashTimerRef = useRef<number | null>(null);
  const pendingJumpIdRef = useRef<string | null>(null);
  const jumpSeqRef = useRef(0);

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
  }, [railTurns, scrollRef]);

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
      if (activeRafRef.current !== null) window.cancelAnimationFrame(activeRafRef.current);
      if (flashTimerRef.current !== null) window.clearTimeout(flashTimerRef.current);
    },
    [],
  );

  // 滚动 / 流式高度变化后重新同步当前激活轮次（吸底跟随与前置加载补偿仍由宿主 sticky 逻辑负责）。
  useLayoutEffect(() => {
    scheduleSyncActiveTurn();
  }, [
    renderedMessages.length,
    visiblePendingUser?.id,
    streamingMessage?.content,
    streamingMessage?.thinking,
    streamingMessage?.toolCalls?.length,
    scheduleSyncActiveTurn,
  ]);

  // 切换会话即作废进行中的跳转与激活态，等新会话消息渲染后重新同步。
  useLayoutEffect(() => {
    jumpSeqRef.current += 1;
    pendingJumpIdRef.current = null;
    setJumpingTurnId(null);
    setJumpFlashId(null);
    setActiveTurnId(null);
    scheduleSyncActiveTurnRef.current();
  }, [activeSessionId]);

  // 借助 IntersectionObserver 在消息高度变动（折叠思考块、图片加载）时同步激活轮次（与完整页同一手法）。
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof IntersectionObserver === 'undefined' || railTurns.length < 2) return undefined;
    const observer = new IntersectionObserver(
      () => {
        scheduleSyncActiveTurn();
      },
      { root: el, threshold: [0, 0.25] },
    );
    el.querySelectorAll<HTMLElement>('[data-turn-anchor]').forEach((node) => observer.observe(node));
    return () => observer.disconnect();
  }, [detail?.id, renderedMessages.length, railTurns.length, scheduleSyncActiveTurn, scrollRef]);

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

  const scrollToTurnMessage = useCallback(
    (msgId: string) => {
      const container = scrollRef.current;
      if (!container) return false;
      const escaped =
        typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(msgId) : msgId;
      const target = container.querySelector<HTMLElement>(`[data-turn-anchor="${escaped}"]`);
      if (!target) return false;
      releaseSticky();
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
    [releaseSticky, scrollRef, triggerJumpFlash],
  );

  const handleSelectTurn = useCallback(
    (turn: ChatTurnIndexItem) => {
      if (loadedMessageIds.has(turn.id)) {
        pendingJumpIdRef.current = null;
        setJumpingTurnId(null);
        scrollToTurnMessage(turn.id);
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
    [loadedMessageIds, onLoadUntilMessage, releaseSticky, scrollToTurnMessage],
  );

  // 跨页跳转落地：loadUntilMessage 把目标轮次所在历史页并入列表后，把抽屉视口带到目标轮次。
  useLayoutEffect(() => {
    const pendingJump = pendingJumpIdRef.current;
    if (!pendingJump || !loadedMessageIds.has(pendingJump)) return;
    pendingJumpIdRef.current = null;
    setJumpingTurnId((prev) => (prev === pendingJump ? null : prev));
    scrollToTurnMessage(pendingJump);
  }, [loadedMessageIds, scrollToTurnMessage]);

  // 抽屉滚动容器同样挂宿主的吸底 handlers；onScroll 追加一次 rAF 节流的激活轮次同步。
  const handleRailScroll = useCallback<React.UIEventHandler<HTMLDivElement>>(
    (event) => {
      scrollHandlers.onScroll(event);
      scheduleSyncActiveTurn();
    },
    [scrollHandlers, scheduleSyncActiveTurn],
  );
  const composedScrollHandlers = useMemo(
    () => ({ ...scrollHandlers, onScroll: handleRailScroll }),
    [scrollHandlers, handleRailScroll],
  );

  return (
    <div className="chat-stage">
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
        className={pluginBuilderMode ? 'qc-popover-body qc-popover-body--builder' : 'qc-popover-body'}
        ref={scrollRef}
        {...composedScrollHandlers}
      >
        {detailError && activeSessionId ? (
          <div className="callout callout--danger qc-callout">
            <span>{detailError}</span>
            <button
              className="btn btn-sm"
              type="button"
              onClick={() => onRetryDetail(activeSessionId)}
            >
              {t.retry}
            </button>
          </div>
        ) : null}

        {sendError ? (
          <div className="callout callout--danger qc-callout" role="alert">
            <span>{sendError}</span>
          </div>
        ) : null}

        {detailLoading && renderedMessages.length === 0 && !detailError ? (
          <div className="qc-popover-empty">{t.loadingSessions}</div>
        ) : null}

        {!detailLoading &&
        !detailError &&
        renderedMessages.length === 0 &&
        !visiblePendingUser &&
        !streamingMessage ? (
          /* 空会话复用完整页的 ChatEmpty 开场推荐：点推荐即走抽屉现有发送链路（onStarter） */
          <ChatEmpty
            onStarter={onStarter}
            disabled={sending}
            pluginBuilderMode={pluginBuilderMode}
            language={language}
          />
        ) : null}

        {showHistoryBar ? (
          <div className="qc-history-bar" aria-live="polite">
            {loadingOlder ? (
              <span className="qc-history-note">{t.loadingOlder}</span>
            ) : olderError && onLoadOlder ? (
              <button
                className="qc-history-btn qc-history-btn--error"
                type="button"
                onClick={onLoadOlder}
              >
                {t.loadOlderRetry}
              </button>
            ) : hasMore && onLoadOlder ? (
              <button className="qc-history-btn" type="button" onClick={onLoadOlder}>
                {t.loadOlder(remainingOlderCount)}
              </button>
            ) : (
              <span className="qc-history-note">{t.historyStart}</span>
            )}
          </div>
        ) : null}

        {renderedMessages.map((msg) => {
          // 停止后本地即置 status=stopped：等服务端落盘对齐期间不得再按流式渲染，
          // 否则「对话已暂停」与扫光实时计时 / 工具行进行中同屏（WHTEST-2645，完整对话页同口径）。
          const isStreaming = Boolean(
            hasStreamOutput && isMessageStreaming(streamingMessage, msg.id),
          );
          return (
            <QuickChatMessageRow
              key={msg.id}
              msg={msg}
              streaming={isStreaming}
              durationSeconds={turnDurations.get(msg.id) ?? null}
              startedAtMs={isStreaming ? liveTurnStartMs : null}
              language={language}
              t={t}
              resolveSopName={resolveSopName}
              sending={sending}
              isTurnAnchor={turnAnchorIdSet.has(msg.id)}
              jumpFlashing={jumpFlashId === msg.id}
              resolvingApprovalId={resolvingApprovalId}
              reissuingApprovalId={reissuingApprovalId}
              copiedMsgId={copiedMsgId}
              locallyExpiredIds={locallyExpiredIds}
              onResolveApproval={onResolveApproval}
              onReissueApproval={onReissueApproval}
              onApprovalExpired={onApprovalExpired}
              onCopyMessage={onCopyMessage}
              showResume={resumeMessageId !== null && msg.id === resumeMessageId}
              onResumeStopped={onResumeStopped}
            />
          );
        })}
        {sending && !hasStreamOutput ? (
          <div className="qc-msg qc-msg--assistant">
            <ChatActivitySection
              thinking={null}
              toolCalls={[]}
              streaming
              hasContent={false}
              variant="quick"
              language={language}
              startedAtMs={liveTurnStartMs}
              queueAhead={streamingMessage?.queueAhead ?? null}
              renderCard={() => null}
            />
          </div>
        ) : null}
      </div>
    </div>
  );
}
