/**
 * 助手消息的统一执行过程（耗时计时 + 多轮思考/工具/中间输出过程稿），外观对齐 dsh（DeepSeek harness）：
 * - 顶部摘要行常驻：dsh 回合折叠头样式（16px 图标盒 + 悬停换箭头、33px 行高 + 0.5px 下缘线），
 *   流式阶段整行文本扫光（ChatShimmer）并实时计时；结束后收起为「已完成 · 用时 X」（带失败补「N 失败」）；
 * - 流式生成中默认展开过程稿：按真实顺序平铺每一步（行距 4px 的 dsh 流式间距），过程体不限高；
 * - 用户手动收起后只保留摘要行；最终回答正文始终单独展示；
 * - 输出结束后自动收起为摘要行；用户手动展开或收起过则保持原样；此时再展开的过程体按 dsh
 *   的分组体口径限高（min(400px, 50vh)）竖向滚动，滚动到顶/底之外的方向带 24px 渐隐；
 * - 思考行：收起为 24px 单行（图标 + 标题 + 2×2 分隔点 + 摘要同段扫光），摘要随流式取最新一行
 *   （动态推进、右缘 48px 渐隐处滑入），settled 后取全文首行省略号截断；
 *   点击整行切换为缩进全文（compact Markdown）；
 * - 工具行：dsh ToolRow 口径（图标分型 + 入参摘要 + 运行中整行扫光），展开为 IN/OUT 卡片；
 * - 审批卡（待审批 / AI 审批中 / 已失效）始终可见，不参与折叠。
 * 完整对话页与快捷对话抽屉共用，样式只复用主题 Token。
 */
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Button } from 'antd';
import { Brain, ChevronDown, ChevronUp, Wrench } from 'lucide-react';
import { AppIcon } from '../../components';
import type { Language } from '../../host';
import { ChatMarkdown } from './ChatMarkdown';
import { ChatShimmer } from './ChatShimmer';
import { ChatSparkIcon } from './ChatPage.icons';
import type { ChatActivityStep, ChatToolCall } from './ChatPage.types';
import {
  CHAT_ACTIVITY_COPY,
  buildActivityEntries,
  computeProcessScrollEdges,
  firstLine,
  formatElapsedSeconds,
  latestStreamingLine,
  splitToolCallsForActivity,
  summarizeToolCalls,
  type ActivityRenderEntry,
} from './chatActivity';
import { useLiveElapsedSeconds } from './useChatLiveElapsed';
import './ChatActivitySection.css';

export type ChatActivityCardLayout = 'approval' | 'step';

/**
 * 生成中的统一状态行：[星标图标] 正在生成回复...
 * 供执行过程实时阶段与回合刚开始（尚未收到任何输出）的占位共用，保证开场与流式中观感一致。
 * text：替换默认「正在生成回复...」的状态文案（如排队中），缺省时用默认文案。
 */
export function ChatGeneratingStatus({ language, text }: { language: Language; text?: string }) {
  const copy = CHAT_ACTIVITY_COPY[language] ?? CHAT_ACTIVITY_COPY.zh;
  return (
    <div className="chat-activity-generating" role="status" aria-live="polite">
      <span className="chat-activity-generating-icon" aria-hidden="true">
        <ChatSparkIcon />
      </span>
      <span>{text ?? copy.generating}</span>
    </div>
  );
}

/**
 * dsh 行首的 16px 图标盒：闲置态显示业务图标，悬停 / 展开时换成箭头（展开为向上箭头），
 * 100ms 透明度过渡，业务图标淡出——折叠 affordance 收在行首，行尾不再放箭头。
 */
function RowLeading({
  idleIcon,
  open,
  expandable = true,
}: {
  idleIcon: ReactNode;
  open: boolean;
  expandable?: boolean;
}) {
  return (
    <span className="chat-activity-leading" aria-hidden="true">
      <span className="chat-activity-leading-idle">{idleIcon}</span>
      {expandable ? (
        <AppIcon icon={open ? ChevronUp : ChevronDown} size={14} className="chat-activity-leading-chevron" />
      ) : null}
    </span>
  );
}

/**
 * 单个思考步骤（dsh ReasoningRow 原生行为）：
 * - 收起：16px 图标盒 +「思考」+ 2×2 分隔点 + 单行摘要；摘要随流式取「最新完成段落的首行」
 *   （段落推进时切换）、结束后取全文首行；流式时右缘 48px 渐隐 + 硬裁（不出省略号），
 *   settled 后省略号截断；标题与摘要在同一段扫光里（运行中）。
 * - 展开：整行点击后切换为缩进全文（compact Markdown），竖向滚动由外层过程体承载。
 */
function ThinkingRow({
  text,
  label,
  ariaLabel,
  autoScroll,
  onToggle,
}: {
  text: string;
  label: string;
  ariaLabel: string;
  /** 该思考片段是否是流式尾部：标题扫光 + 段落首行摘要 + 右缘渐隐都随它启用。 */
  autoScroll: boolean;
  /** 用户手动点开 / 收起思考行：用于流式结束后保留用户操作，不自动收起。 */
  onToggle?: () => void;
}) {
  const [open, setOpen] = useState(false);
  // 收起摘要：流式尾部取最新一行（随输出动态推进、右缘渐隐处滑入），settled 后取全文首行；剔除加粗标记。
  const summaryText = autoScroll ? latestStreamingLine(text) : firstLine(text);
  const summary = useMemo(() => summaryText.replaceAll('**', ''), [summaryText]);

  return (
    <div className={`chat-activity-thought${open ? ' is-open' : ''}`}>
      <Button
        variant="text"
        color="default"
        className="chat-activity-row-head"
        aria-expanded={open}
        aria-label={ariaLabel}
        title={ariaLabel}
        onClick={() => {
          onToggle?.();
          setOpen((prev) => !prev);
        }}
      >
        <RowLeading idleIcon={<AppIcon icon={Brain} size={14} />} open={open} />
        {/* 不能包在 Fragment 里：antd Button 会给 Fragment 再套一层 span，标题落不进 flex 行、错位。
            dsh 口径：标题与收起摘要在同一段扫光里；摘要为空时行只剩标题，不渲染分隔点。 */}
        <ChatShimmer active={autoScroll} className="chat-activity-title-box">
          <span className="chat-activity-row-title">{label}</span>
          {!open && summary ? (
            <span className="chat-activity-kind-dot" data-shimmer-decoration aria-hidden="true" />
          ) : null}
          {!open && summary ? (
            <span
              className="chat-activity-thought-preview"
              data-streaming={autoScroll || undefined}
            >
              {summary}
            </span>
          ) : null}
        </ChatShimmer>
      </Button>
      {open ? (
        <div className="chat-activity-thought-body" aria-label={ariaLabel}>
          <ChatMarkdown content={text} />
        </div>
      ) : null}
    </div>
  );
}

export interface ChatActivitySectionProps {
  thinking?: string | null;
  /** 已按 visibleToolCalls 过滤（不含旧 sop_step 卡片）的工具调用列表。 */
  toolCalls: ChatToolCall[];
  /** 有序执行步骤（思考片段、工具调用与中间输出按实际顺序交错）；缺省时按 thinking + toolCalls 回退。 */
  activitySteps?: readonly ChatActivityStep[] | null;
  streaming?: boolean;
  hasContent?: boolean;
  variant: 'full' | 'quick';
  language: Language;
  /** 本轮最终耗时（秒，服务端落盘）；流式阶段由组件内部按 startedAtMs 实时计时；缺省（旧消息）时不显示耗时行。 */
  durationSeconds?: number | null;
  /** 本轮开始时间（毫秒，用户消息时间戳配对）；流式计时起点，缺省时组件本地起表。 */
  startedAtMs?: number | null;
  /** 回合在模型并发闸门外排队时前面还有几个回合（纯前端瞬态字段）；缺省 / null = 没在排队，显示默认生成文案。 */
  queueAhead?: number | null;
  /** 审批卡按 approval 布局渲染，过程步骤按 step 布局渲染（均由调用方把 ChatToolCallCard 的 props 收口）。 */
  renderCard: (call: ChatToolCall, index: number, layout: ChatActivityCardLayout) => ReactNode;
}

export function ChatActivitySection({
  thinking,
  toolCalls,
  activitySteps = null,
  streaming = false,
  hasContent = false,
  variant,
  language,
  durationSeconds = null,
  startedAtMs = null,
  queueAhead = null,
  renderCard,
}: ChatActivitySectionProps) {
  const liveElapsedSeconds = useLiveElapsedSeconds(Boolean(streaming), startedAtMs);
  const copy = CHAT_ACTIVITY_COPY[language] ?? CHAT_ACTIVITY_COPY.zh;
  const { approvalCards } = useMemo(() => splitToolCallsForActivity(toolCalls), [toolCalls]);
  const entries = useMemo(
    () => buildActivityEntries({ steps: activitySteps, thinking, toolCalls }),
    [activitySteps, thinking, toolCalls],
  );
  const summary = useMemo(() => summarizeToolCalls(toolCalls), [toolCalls]);
  const hasProcess = entries.length > 0;
  const latestEntry = entries.length > 0 ? entries[entries.length - 1] : null;
  const isLive = Boolean(streaming);
  const showGenerating = Boolean(streaming && !hasContent);
  // 流式阶段默认展开过程稿（agent 循环每步实时可见）；历史消息保持收起。
  const [open, setOpen] = useState(streaming);
  // 用户手动展开 / 收起过任一层级：输出结束后保持用户选择，不再自动收起。
  const userToggledRef = useRef(false);
  const markUserToggled = () => {
    userToggledRef.current = true;
  };
  const wasStreamingRef = useRef(streaming);
  // 用 layout effect：结束帧先收起再绘制，避免展开态在最终回答落定瞬间闪一帧。
  useLayoutEffect(() => {
    if (streaming && !wasStreamingRef.current) {
      userToggledRef.current = false;
      setOpen(true);
    }
    if (wasStreamingRef.current && !streaming && !userToggledRef.current) {
      // 输出结束自动收起完整过程稿（回到摘要行）；用户手动展开 / 收起过则保持原样。
      setOpen(false);
    }
    wasStreamingRef.current = streaming;
  }, [streaming]);

  // 展开且回合已结束的过程体按 dsh 分组体口径限高竖向滚动；流式中的过程体不限高（消息列表吸底跟随）。
  const capped = open && !isLive;
  const bodyRef = useRef<HTMLDivElement>(null);
  const [scrollEdges, setScrollEdges] = useState<{ up: boolean; down: boolean }>({ up: false, down: false });
  useEffect(() => {
    if (!capped) {
      setScrollEdges((prev) => (prev.up || prev.down ? { up: false, down: false } : prev));
      return;
    }
    const el = bodyRef.current;
    if (!el) return;
    const sync = () => {
      const next = computeProcessScrollEdges(el);
      setScrollEdges((prev) => (prev.up === next.up && prev.down === next.down ? prev : next));
    };
    sync();
    el.addEventListener('scroll', sync, { passive: true });
    // 步骤行展开 / 收起、图片加载都会改变内容高度，尺寸变化后重算渐隐边界。
    const observer =
      typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => sync());
    observer?.observe(el);
    return () => {
      el.removeEventListener('scroll', sync);
      observer?.disconnect();
    };
  }, [capped, entries.length]);

  const effectiveDurationSeconds = streaming ? liveElapsedSeconds : durationSeconds;
  const durationLabel =
    effectiveDurationSeconds !== null &&
    effectiveDurationSeconds !== undefined &&
    Number.isFinite(effectiveDurationSeconds)
      ? copy.duration(formatElapsedSeconds(effectiveDurationSeconds))
      : null;
  // 收起头（dsh TurnProcessNodeView 口径）：流式只报实时用时（整行扫光）；
  // 结束后「已完成 · 用时 X」，带失败时补「N 失败」。工具数 / 工具名不再上收起头（dsh 无此信息）。
  const summaryLine = (() => {
    if (isLive) return '';
    const parts = [copy.done];
    if (summary.failedCount > 0) parts.push(copy.failedCount(summary.failedCount));
    return parts.join(' · ');
  })();

  if (!hasProcess && approvalCards.length === 0 && !durationLabel) return null;

  const activeThinkingKey =
    streaming && latestEntry?.kind === 'thinking' ? latestEntry.key : null;

  const renderThinkingEntry = (entry: ActivityRenderEntry) => (
    <ThinkingRow
      key={entry.key}
      text={entry.text || ''}
      label={copy.thinking}
      ariaLabel={copy.thinkingAria}
      autoScroll={entry.key === activeThinkingKey}
      onToggle={markUserToggled}
    />
  );

  const renderToolEntry = (entry: ActivityRenderEntry) => {
    const call = entry.call;
    if (!call) return null;
    return (
      <div
        key={entry.key}
        className="chat-activity-step chat-activity-step--tool"
        data-tool-status={call.status || ''}
      >
        <div className="chat-activity-step-body" onClick={markUserToggled}>
          {renderCard(call, entry.callIndex ?? 0, 'step')}
        </div>
      </div>
    );
  };

  const renderEntry = (entry: ActivityRenderEntry) => {
    if (entry.kind === 'text') {
      return (
        <div key={entry.key} className="chat-activity-output">
          <ChatMarkdown content={entry.text || ''} />
        </div>
      );
    }
    return entry.kind === 'thinking' ? renderThinkingEntry(entry) : renderToolEntry(entry);
  };

  return (
    <div className={`chat-activity chat-activity--${variant}${isLive ? ' is-live' : ''}`}>
      {hasProcess ? (
        <div className="chat-activity-process">
          <Button
            variant="text"
            color="default"
            className="chat-activity-head"
            aria-expanded={open}
            aria-label={copy.toggleAria}
            title={copy.toggleAria}
            onClick={() => {
              markUserToggled();
              setOpen((prev) => !prev);
            }}
          >
            <RowLeading
              idleIcon={<AppIcon icon={summary.total > 0 ? Wrench : Brain} size={14} />}
              open={open}
            />
            {/* 运行中整行文本扫光（dsh 过程分组头口径）；「已完成」在前、用时数字等宽在后。 */}
            <ChatShimmer active={isLive} className="chat-activity-head-shimmer">
              {summaryLine ? <span className="chat-activity-summary-text">{summaryLine}</span> : null}
              {summaryLine && durationLabel ? (
                <span className="chat-activity-head-dot" data-shimmer-decoration aria-hidden="true" />
              ) : null}
              {durationLabel ? <span className="chat-activity-duration">{durationLabel}</span> : null}
            </ChatShimmer>
          </Button>
          {open ? (
            <div
              ref={bodyRef}
              className={`chat-activity-body${capped ? ' is-capped' : ''}${
                capped && scrollEdges.up ? ' fade-top' : ''
              }${capped && scrollEdges.down ? ' fade-bottom' : ''}`}
            >
              {entries.map((entry) => renderEntry(entry))}
            </div>
          ) : null}
        </div>
      ) : durationLabel ? (
        <div className="chat-activity-live-head">
          <span className="chat-activity-duration">{durationLabel}</span>
        </div>
      ) : null}
      {!hasProcess && showGenerating ? (
        <ChatGeneratingStatus
          language={language}
          text={queueAhead != null ? copy.queued(queueAhead) : undefined}
        />
      ) : null}
      {approvalCards.length > 0 ? (
        <div className="chat-activity-approvals">
          {approvalCards.map((call, position) => {
            const index = Math.max(0, toolCalls.indexOf(call));
            return (
              <div
                key={call.approvalId || call.toolCallId || `${call.name || call.tool || 'approval'}-${position}`}
                className="chat-activity-approval"
              >
                {renderCard(call, index, 'approval')}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
