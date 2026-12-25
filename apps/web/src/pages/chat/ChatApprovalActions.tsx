/**
 * 工具审批卡片与操作栏：
 * - 实时倒计时（MM:SS，最后 60 秒警示色）
 * - 到期或服务端判定失效后自动置灰并禁用「允许执行 / 拒绝」，防止误点触发 409
 * - 提供「重新发起审批」一键重试入口，同时供完整对话与快捷对话抽屉复用。
 */
import { useEffect, useState } from 'react';
import { Bot, ChevronDown, ChevronUp, Wrench } from 'lucide-react';
import { AppIcon } from '../../components';
import type { Language } from '../../host';
import {
  computeCalibratedRemainingSeconds,
  formatCountdown,
  resolveCardClockOffsetMs,
} from './approvalClock';
import type { ChatMessage, ChatToolCall } from './ChatPage.types';
import {
  TOOL_PROGRESS_COPY,
  deriveToolSummary,
  isFailedToolCall,
  isRunningToolCall,
  toolStepStatusLabel,
} from './chatActivity';
import { ChatShimmer } from './ChatShimmer';
import './ChatApprovalActions.css';

export { formatCountdown };

interface ApprovalCopy {
  allow: string;
  deny: string;
  resolving: string;
  pendingBadge: string;
  expiredBadge: string;
  aiReviewingBadge: string;
  aiApprovedTag: string;
  aiBlockedTag: string;
  expiredDisabledTitle: string;
  reinitiate: string;
  reinitiating: string;
  reinitiateTitle: string;
  /** 工具步骤行展开后 IN/OUT 卡的侧栏标签（dsh ioCard 口径）。 */
  input: string;
  output: string;
  remaining: (formatted: string) => string;
}

const APPROVAL_COPY: Record<Language, ApprovalCopy> = {
  zh: {
    allow: '允许执行',
    deny: '拒绝',
    resolving: '执行中…',
    pendingBadge: '待审批',
    expiredBadge: '已失效',
    aiReviewingBadge: 'AI 审批中',
    aiApprovedTag: 'AI 放行',
    aiBlockedTag: 'AI 拦截',
    expiredDisabledTitle: '该审批已失效，请点击右侧「重新发起审批」',
    reinitiate: '重新发起审批',
    reinitiating: '重新发起中…',
    reinitiateTitle: '在当前审批单上重新生成有效审批，无需重发消息',
    input: '入参',
    output: '输出',
    remaining: (formatted) => `剩余 ${formatted}`,
  },
  en: {
    allow: 'Allow',
    deny: 'Deny',
    resolving: 'Running…',
    pendingBadge: 'Pending',
    expiredBadge: 'Expired',
    aiReviewingBadge: 'AI reviewing',
    aiApprovedTag: 'AI allowed',
    aiBlockedTag: 'AI blocked',
    expiredDisabledTitle: 'This approval has expired. Click "Re-request approval" to try again.',
    reinitiate: 'Re-request approval',
    reinitiating: 'Re-requesting…',
    reinitiateTitle: 'Issue a fresh approval for this tool call without re-sending a message',
    input: 'Input',
    output: 'Output',
    remaining: (formatted) => `${formatted} left`,
  },
};

export interface ApprovalCountdownState {
  /** 是否属于审批卡片（待审批或已失效）。 */
  isApprovalCard: boolean;
  /** 当前仍处于可点击的有效待审批状态。 */
  isActivePending: boolean;
  /** 审批已失效（后端返回 status=expired 或前端校正后倒计时归零）。 */
  isExpired: boolean;
  /** 剩余秒数；无 expiresAt 时为 null。 */
  remainingSeconds: number | null;
  /** 倒计时格式化文本（MM:SS）。 */
  formattedRemaining: string | null;
}

export function useApprovalCountdown(call: ChatToolCall): ApprovalCountdownState {
  const isBackendExpired = call.status === 'expired';
  const isBackendPending = call.status === 'pending_approval' && Boolean(call.approvalId);

  const computeRemaining = (): number | null => {
    if (!isBackendPending) return null;
    const now = Date.now();
    const offsetMs = resolveCardClockOffsetMs(call, now);
    return computeCalibratedRemainingSeconds(call, now, offsetMs);
  };

  const [remainingSeconds, setRemainingSeconds] = useState<number | null>(computeRemaining);

  useEffect(() => {
    if (!isBackendPending || !call.expiresAt) {
      setRemainingSeconds(null);
      return;
    }
    const update = (): number | null => {
      const now = Date.now();
      const offsetMs = resolveCardClockOffsetMs(call, now);
      const next = computeCalibratedRemainingSeconds(call, now, offsetMs);
      setRemainingSeconds(next);
      return next;
    };
    const initial = update();
    if (initial === null || initial <= 0) return;

    const timer = window.setInterval(() => {
      const current = update();
      if (current === null || current <= 0) {
        window.clearInterval(timer);
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [isBackendPending, call.approvalId, call.expiresAt, call.serverNow, call.remainingSeconds]);

  const timedOut = isBackendPending && remainingSeconds !== null && remainingSeconds <= 0;
  const isExpired = isBackendExpired || timedOut;
  const isActivePending = isBackendPending && !isExpired;
  const isApprovalCard = isBackendPending || isBackendExpired;

  return {
    isApprovalCard,
    isActivePending,
    isExpired,
    remainingSeconds: isActivePending ? remainingSeconds : null,
    formattedRemaining:
      isActivePending && remainingSeconds !== null ? formatCountdown(remainingSeconds) : null,
  };
}

export function resolveMessageApprovalTag(
  message: ChatMessage,
  locallyExpiredIds: ReadonlySet<string>,
  language: Language,
): string | undefined {
  if (!message.tag) return undefined;
  const t = APPROVAL_COPY[language] ?? APPROVAL_COPY.zh;
  if (message.tag === '已失效') return t.expiredBadge;
  if (message.tag !== '待审批') return message.tag;
  const toolCalls = message.toolCalls ?? [];
  const approvalCards = toolCalls.filter(
    (c) => (c.status === 'pending_approval' && Boolean(c.approvalId)) || c.status === 'expired',
  );
  if (approvalCards.length === 0) return t.pendingBadge;
  const allExpired = approvalCards.every(
    (c) => c.status === 'expired' || (c.approvalId ? locallyExpiredIds.has(c.approvalId) : false),
  );
  return allExpired ? t.expiredBadge : t.pendingBadge;
}

function ClockIcon() {
  return (
    <svg
      className="chat-apr-timer-icon"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="8" cy="8" r="6" />
      <path d="M8 4.6V8l2.2 1.4" />
    </svg>
  );
}

function RefreshIcon() {
  return (
    <svg
      className="chat-apr-reinitiate-icon"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M13.5 8a5.5 5.5 0 1 1-1.45-3.73" />
      <path d="M13.5 2.75v2.75h-2.75" />
    </svg>
  );
}

/** 工具入参格式化为 IN 卡文本（dsh ioCard 的 IN 区口径）：两行缩进 JSON，无有效入参返回 null。 */
function formatToolArguments(args: Record<string, unknown> | undefined): string | null {
  if (!args || typeof args !== 'object' || Array.isArray(args)) return null;
  if (Object.keys(args).length === 0) return null;
  try {
    return JSON.stringify(args, null, 2);
  } catch {
    // 入参里出现不可序列化值（理论不可能：数据来自服务端 JSON），放弃展示而不是让卡片挂掉。
    return null;
  }
}

export interface ChatToolCallCardProps {
  call: ChatToolCall;
  variant: 'full' | 'quick';
  language: Language;
  /** 呈现形态：card = 独立工具卡（审批卡等）；step = 执行过程串行线里的单行步骤。 */
  layout?: 'card' | 'step';
  sending?: boolean;
  /**
   * approval.decide（docs/PERMISSION-ACTIONS.md §2）：对话内审批的「允许执行 / 拒绝」与「重新发起审批」
   * 都收口在这个点（含对话内审批，服务端对 resume / reissue 同样校验）。缺省 true（调用方所在页面已覆盖）；
   * 没有它时调用方不给裁决回调，卡片只展示状态。
   */
  canDecide?: boolean;
  resolvingApprovalId?: string | null;
  reissuingApprovalId?: string | null;
  onResolveApproval?: (requestId: string, decision: 'allow' | 'deny') => void;
  onReinitiateApproval?: (requestId: string) => void;
  onApprovalExpired?: (approvalId: string) => void;
}

export function ChatToolCallCard({
  call,
  variant,
  language,
  layout = 'card',
  sending = false,
  canDecide = true,
  resolvingApprovalId,
  reissuingApprovalId,
  onResolveApproval,
  onReinitiateApproval,
  onApprovalExpired,
}: ChatToolCallCardProps) {
  const t = APPROVAL_COPY[language] ?? APPROVAL_COPY.zh;
  const countdown = useApprovalCountdown(call);

  useEffect(() => {
    if (countdown.isExpired && call.approvalId && onApprovalExpired) {
      onApprovalExpired(call.approvalId);
    }
  }, [countdown.isExpired, call.approvalId, onApprovalExpired]);

  const isResolving = Boolean(
    countdown.isActivePending && call.approvalId && resolvingApprovalId === call.approvalId,
  );
  const isReissuing = Boolean(
    countdown.isExpired && call.approvalId && reissuingApprovalId === call.approvalId,
  );
  const isReviewing = call.status === 'ai_reviewing';
  const isAiDecided = call.approvalSource === 'ai' && !isReviewing && !countdown.isApprovalCard;
  // 工具执行期进度心跳（tool_progress）：运行中的工具卡默认展开并展示最新一条进度文本，
  // 完成后该卡被同 id 的结果卡替换（progressText 一并清掉）。
  const progressCopy = TOOL_PROGRESS_COPY[language] ?? TOOL_PROGRESS_COPY.zh;
  const showProgress = call.status === 'running' && Boolean(call.progressText);
  const isStep = layout === 'step';
  // dsh ToolRow 口径：运行中整行文本扫光（不再用转圈 spinner 与「执行中」文案）；
  // 失败 / 拒绝 / 中断保留可见状态文案并染红（dsh error 行口径）。
  const running = isRunningToolCall(call);
  const stepStatus = isStep && !running ? toolStepStatusLabel(call.status, call.badge, language) : null;
  const stepSummary = isStep ? deriveToolSummary(call) : '';
  const stepArgsText = isStep ? formatToolArguments(call.arguments) : null;
  const stepImages = call.images && call.images.length > 0;
  const hasStepDetails = Boolean(showProgress || stepArgsText || call.output || stepImages);
  const detailsClass = `${variant === 'full' ? 'msg-tool' : 'qc-tool'} ${
    isStep ? 'chat-step' : 'chat-apr-card'
  }${countdown.isExpired ? ' is-expired' : ''}`;
  const defaultBadgeClass = variant === 'full' ? 'chat-msg-tool-badge' : 'qc-tool-badge';
  const outputClass = variant === 'full' ? 'msg-tool-output' : 'qc-tool-output';
  const imagesClass = variant === 'full' ? 'msg-tool-images' : 'qc-tool-images';
  const [enlargedImageKey, setEnlargedImageKey] = useState<string | null>(null);

  const renderBadge = () => {
    if (countdown.isExpired) {
      return (
        <span className="chat-apr-badge chat-apr-badge--expired" data-approval-state="expired">
          {t.expiredBadge}
        </span>
      );
    }
    if (isReviewing) {
      return (
        <span className="chat-apr-badge chat-apr-badge--pending" data-approval-state="ai_reviewing">
          {t.aiReviewingBadge}
        </span>
      );
    }
    if (countdown.isActivePending) {
      return (
        <span className="chat-apr-badge chat-apr-badge--pending" data-approval-state="pending">
          {t.pendingBadge}
        </span>
      );
    }
    return call.badge ? <span className={defaultBadgeClass}>{call.badge}</span> : null;
  };

  // 没有裁决能力位（approval.decide）或调用方没给裁决回调时不渲染任何审批动作，卡片只展示状态。
  const decideAllowed = canDecide && Boolean(onResolveApproval || onReinitiateApproval);
  const showActions = countdown.isApprovalCard && decideAllowed;
  const isUrgent = countdown.remainingSeconds !== null && countdown.remainingSeconds <= 60;
  const actionLocked = Boolean(resolvingApprovalId) || Boolean(reissuingApprovalId) || sending;

  return (
    <details
      className={detailsClass}
      open={
        isStep
          ? showProgress || undefined
          : countdown.isApprovalCard || isReviewing || showProgress || undefined
      }
      data-tool-approval-status={
        countdown.isExpired
          ? 'expired'
          : isReviewing
            ? 'ai_reviewing'
            : countdown.isActivePending
              ? 'pending'
              : call.status || ''
      }
    >
      <summary className="collapsible-head">
        {isStep ? (
          <>
            {/* dsh 行首图标盒：业务图标悬停淡出换箭头，展开后固定为向上箭头。 */}
            <span className="chat-activity-leading" aria-hidden="true">
              <span className="chat-activity-leading-idle">
                {call.kind === 'subagent' ? (
                  <AppIcon icon={Bot} size={14} />
                ) : (
                  <AppIcon icon={Wrench} size={14} />
                )}
              </span>
              {hasStepDetails ? (
                <>
                  <AppIcon icon={ChevronDown} size={14} className="chat-activity-leading-chevron" />
                  <AppIcon
                    icon={ChevronUp}
                    size={14}
                    className="chat-activity-leading-chevron chat-activity-leading-chevron--open"
                  />
                </>
              ) : null}
            </span>
            {/* 运行中整行扫光（dsh ToolRow 口径）；AI 裁决标签与失败状态留在扫光外保持本色。 */}
            <ChatShimmer active={running} className="chat-step-summary-box">
              <span className="chat-step-name">{call.name}</span>
              {stepSummary ? (
                <span className="chat-step-sep" data-shimmer-decoration aria-hidden="true" />
              ) : null}
              {stepSummary ? (
                <span className="chat-step-summary-text">{stepSummary}</span>
              ) : null}
            </ChatShimmer>
            {isAiDecided ? (
              <span
                className={`chat-apr-ai-tag${call.approvalDecision === 'deny' ? ' is-blocked' : ''}`}
                data-approval-source="ai"
                title={call.approvalReason || undefined}
              >
                {call.approvalDecision === 'deny' ? t.aiBlockedTag : t.aiApprovedTag}
              </span>
            ) : null}
            {stepStatus ? (
              <span className={`chat-step-status${isFailedToolCall(call) ? ' is-error' : ''}`}>
                {stepStatus}
              </span>
            ) : null}
          </>
        ) : (
          <>
            <span>{call.name}</span>
            {isAiDecided ? (
              <span
                className={`chat-apr-ai-tag${call.approvalDecision === 'deny' ? ' is-blocked' : ''}`}
                data-approval-source="ai"
                title={call.approvalReason || undefined}
              >
                {call.approvalDecision === 'deny' ? t.aiBlockedTag : t.aiApprovedTag}
              </span>
            ) : null}
            {renderBadge()}
          </>
        )}
      </summary>
      {showProgress ? (
        <div className="chat-tool-progress" data-tool-progress="running">
          <span className="chat-tool-progress-label">{progressCopy.label}</span>
          <span className="chat-tool-progress-text">{call.progressText}</span>
        </div>
      ) : null}
      {isStep ? (
        stepArgsText || call.output ? (
          <div className="chat-tool-io">
            {stepArgsText ? (
              <div className="chat-tool-io-section">
                <span className="chat-tool-io-label">{t.input}</span>
                <span className="chat-tool-io-text">{stepArgsText}</span>
              </div>
            ) : null}
            {stepArgsText && call.output ? (
              <span className="chat-tool-io-divider" aria-hidden="true" />
            ) : null}
            {call.output ? (
              <div className="chat-tool-io-section">
                <span className="chat-tool-io-label">{t.output}</span>
                <span className="chat-tool-io-text" data-error={isFailedToolCall(call) || undefined}>
                  {call.output}
                </span>
              </div>
            ) : null}
          </div>
        ) : null
      ) : call.output ? (
        <div className={outputClass}>{call.output}</div>
      ) : null}
      {call.images && call.images.length > 0 ? (
        <div className={imagesClass}>
          {call.images.map((img) => {
            const imgKey = img.id || img.url || img.name || '';
            const enlarged = enlargedImageKey !== null && enlargedImageKey === imgKey;
            return (
              <img
                key={imgKey}
                src={img.url || img.dataUrl}
                alt={img.name || call.name}
                loading="lazy"
                className={`${imagesClass}-item${enlarged ? ' is-enlarged' : ''}`}
                onClick={() => setEnlargedImageKey(enlarged ? null : imgKey)}
              />
            );
          })}
        </div>
      ) : null}
      {showActions ? (
        <div className="chat-apr-actions">
          {countdown.isExpired ? (
            <>
              {canDecide && onResolveApproval ? (
                <div className="chat-apr-btn-group">
                  <button
                    className="chat-apr-btn-disabled"
                    type="button"
                    disabled
                    aria-disabled="true"
                    title={t.expiredDisabledTitle}
                  >
                    {t.allow}
                  </button>
                  <button
                    className="chat-apr-btn-ghost-disabled"
                    type="button"
                    disabled
                    aria-disabled="true"
                    title={t.expiredDisabledTitle}
                  >
                    {t.deny}
                  </button>
                </div>
              ) : null}
              {onReinitiateApproval && call.approvalId ? (
                <button
                  className="chat-apr-reinitiate"
                  type="button"
                  disabled={actionLocked}
                  title={t.reinitiateTitle}
                  data-approval-reinitiate="true"
                  onClick={() => call.approvalId && onReinitiateApproval(call.approvalId)}
                >
                  <RefreshIcon />
                  <span>{isReissuing ? t.reinitiating : t.reinitiate}</span>
                </button>
              ) : null}
            </>
          ) : (
            <>
              <div className="chat-apr-btn-group">
                <button
                  className="btn btn-primary btn-sm"
                  type="button"
                  disabled={actionLocked}
                  onClick={() => call.approvalId && onResolveApproval?.(call.approvalId, 'allow')}
                >
                  {isResolving ? t.resolving : t.allow}
                </button>
                <button
                  className="btn btn-ghost btn-sm"
                  type="button"
                  disabled={actionLocked}
                  onClick={() => call.approvalId && onResolveApproval?.(call.approvalId, 'deny')}
                >
                  {t.deny}
                </button>
              </div>
              {countdown.formattedRemaining ? (
                <span
                  className={`chat-apr-timer${isUrgent ? ' is-urgent' : ''}`}
                  data-approval-countdown="true"
                  aria-live="off"
                >
                  <ClockIcon />
                  <span>{t.remaining(countdown.formattedRemaining)}</span>
                </span>
              ) : null}
            </>
          )}
        </div>
      ) : null}
    </details>
  );
}
