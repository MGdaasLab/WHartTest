/**
 * 圆形发送按钮 + 外圈上下文进度环 + 只读悬浮明细卡（完整对话页与快捷对话抽屉共用）。
 * 进度环以 AntD Progress 为语义与视觉载体，外层容器承接 hover 与 focus，确保发送键禁用时仍可查看上下文占用与调用指标（WHTEST-850：键盘可达）。
 * 发送键禁用态用 aria-disabled 而非原生 disabled：保持可聚焦，Tab 空闲态也能开卡；
 * 禁用时点击 / 回车不发送，给出「先输入内容」的瞬时提示（WHTEST-983）。
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import type { Language } from '../../host/ThemeProvider';
import { StopIcon } from './ChatPage.icons';
import type { ChatContextWindow } from './ChatPage.types';
import {
  computeHoverCardPosition,
  formatContextSummary,
  formatTokenSpeed,
  resolveTelemetrySnapshot,
  type HoverCardPosition,
} from './chatContextRing';
import './ChatSendWithContextRing.css';
import { Card, Button, Progress } from 'antd';
import { Send } from 'lucide-react';


const RING_COPY: Record<
  Language,
  {
    title: string;
    progressAria: string;
    valueText: (pct: number, ratio: string) => string;
    fragments: (enabled: number, total: number) => string;
    telemetryTitle: string;
    callsCount: (requests: number, tools: number) => string;
    sessionTotals: string;
    speedLabel: string;
    speedAvg: (avg: string) => string;
    cacheLabel: string;
    cacheHitSub: (read: string, write: string | null) => string;
    cacheWriteOnly: (write: string) => string;
    cacheMiss: string;
    ttftLabel: string;
    durationSub: (dur: string) => string;
    ioLabel: string;
    totalSub: (total: string) => string;
    uncachedSub: (uncached: string) => string;
    compressed: string;
    compressedCount: (count: number) => string;
    blockedHint: string;
  }
> = {
  zh: {
    title: '上下文窗口',
    progressAria: '上下文窗口占用',
    valueText: (pct, ratio) => `上下文窗口已占用 ${pct}%（${ratio}）`,
    fragments: (enabled, total) => `片段 ${enabled}/${total}`,
    telemetryTitle: '调用指标',
    callsCount: (requests, tools) =>
      tools > 0 ? `${requests} 次调用 · ${tools} 工具` : `${requests} 次调用`,
    sessionTotals: '会话累计',
    speedLabel: '输出速度',
    speedAvg: (avg) => `均值 ${avg}`,
    cacheLabel: '缓存命中',
    cacheHitSub: (read, write) => (write ? `读 ${read} · 写 ${write}` : `命中 ${read}`),
    cacheWriteOnly: (write) => `写入 ${write}`,
    cacheMiss: '未命中',
    ttftLabel: '首字 / 耗时',
    durationSub: (dur) => `总耗时 ${dur}`,
    ioLabel: '输入 / 输出',
    totalSub: (total) => `总计 ${total}`,
    uncachedSub: (uncached) => `未缓存 ${uncached}`,
    compressed: '历史已压缩',
    compressedCount: (count) => `已压缩 ${count} 条早期消息`,
    blockedHint: '输入内容后即可发送',
  },
  en: {
    title: 'Context window',
    progressAria: 'Context window usage',
    valueText: (pct, ratio) => `Context window ${pct}% used (${ratio})`,
    fragments: (enabled, total) => `${enabled}/${total} fragments`,
    telemetryTitle: 'Telemetry',
    callsCount: (requests, tools) =>
      tools > 0
        ? `${requests} ${requests === 1 ? 'call' : 'calls'} · ${tools} ${tools === 1 ? 'tool' : 'tools'}`
        : `${requests} ${requests === 1 ? 'call' : 'calls'}`,
    sessionTotals: 'Session totals',
    speedLabel: 'Speed',
    speedAvg: (avg) => `Avg ${avg}`,
    cacheLabel: 'Prompt cache',
    cacheHitSub: (read, write) => (write ? `R ${read} · W ${write}` : `Hit ${read}`),
    cacheWriteOnly: (write) => `Write ${write}`,
    cacheMiss: 'No hit',
    ttftLabel: 'TTFT / Time',
    durationSub: (dur) => `Total ${dur}`,
    ioLabel: 'In / Out',
    totalSub: (total) => `Total ${total}`,
    uncachedSub: (uncached) => `Uncached ${uncached}`,
    compressed: 'History compacted',
    compressedCount: (count) => `${count} earlier msgs compacted`,
    blockedHint: 'Type a message to send',
  },
};

export interface ChatSendWithContextRingProps {
  sending: boolean;
  canSend: boolean;
  sendLabel: string;
  stopLabel: string;
  onSend: () => void;
  onStop: () => void;
  context: ChatContextWindow | null;
  compact?: boolean;
  className?: string;
  language: Language;
}

export function ChatSendWithContextRing({
  sending,
  canSend,
  sendLabel,
  stopLabel,
  onSend,
  onStop,
  context,
  compact = false,
  className,
  language,
}: ChatSendWithContextRingProps) {
  const copy = RING_COPY[language] ?? RING_COPY.zh;
  const cardId = useId();
  const wrapRef = useRef<HTMLDivElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const [cardOpen, setCardOpen] = useState(false);
  const [pos, setPos] = useState<HoverCardPosition | null>(null);
  const [blockedHint, setBlockedHint] = useState(false);
  const hintTimerRef = useRef<number | null>(null);

  const summary = formatContextSummary(context);
  const canShowCard = summary.hasContext;

  const clearTimers = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const scheduleOpen = useCallback(() => {
    if (!canShowCard) return;
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    if (cardOpen || openTimerRef.current !== null) return;
    openTimerRef.current = window.setTimeout(() => {
      openTimerRef.current = null;
      setCardOpen(true);
    }, 150);
  }, [canShowCard, cardOpen]);

  const scheduleClose = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
    }
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      setCardOpen(false);
    }, 180);
  }, []);

  const closeImmediately = useCallback(() => {
    clearTimers();
    setCardOpen(false);
    setPos(null);
  }, [clearTimers]);

  /* 禁用态被点击 / 回车激活：不发送，瞬时提示先输入内容；role="status" 让读屏同步播报 */
  const showBlockedHint = useCallback(() => {
    if (hintTimerRef.current !== null) window.clearTimeout(hintTimerRef.current);
    setBlockedHint(true);
    hintTimerRef.current = window.setTimeout(() => {
      hintTimerRef.current = null;
      setBlockedHint(false);
    }, 2400);
  }, []);

  useEffect(
    () => () => {
      clearTimers();
      if (hintTimerRef.current !== null) {
        window.clearTimeout(hintTimerRef.current);
        hintTimerRef.current = null;
      }
    },
    [clearTimers],
  );

  useEffect(() => {
    if (!canShowCard && cardOpen) {
      closeImmediately();
    }
  }, [canShowCard, cardOpen, closeImmediately]);

  const reposition = useCallback(() => {
    const anchor = wrapRef.current;
    const panel = cardRef.current;
    if (!anchor || !panel) return;
    const rect = anchor.getBoundingClientRect();
    const next = computeHoverCardPosition(
      rect,
      panel.offsetWidth || 304,
      panel.offsetHeight || 220,
      window.innerWidth,
      window.innerHeight,
    );
    setPos((prev) => (prev && prev.top === next.top && prev.left === next.left ? prev : next));
  }, []);

  useLayoutEffect(() => {
    if (!cardOpen) return;
    reposition();
    const frame = window.requestAnimationFrame(() => reposition());
    return () => window.cancelAnimationFrame(frame);
  }, [cardOpen, context, reposition]);

  useEffect(() => {
    if (!cardOpen) return;
    const onReflow = () => reposition();
    window.addEventListener('resize', onReflow);
    window.addEventListener('scroll', onReflow, true);
    return () => {
      window.removeEventListener('resize', onReflow);
      window.removeEventListener('scroll', onReflow, true);
    };
  }, [cardOpen, reposition]);

  /* WCAG 1.4.13：按 Escape 立即关闭悬浮卡且不冒泡误关外层快捷对话抽屉 */
  useEffect(() => {
    if (!cardOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      closeImmediately();
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [cardOpen, closeImmediately]);

  const visibleGroups = (context?.groups ?? [])
    .filter((group) => typeof group.groupTokensK === 'number' && group.groupTokensK > 0)
    .slice(0, 4);
  const telemetry = resolveTelemetrySnapshot(context?.telemetry);
  const compressedCount = Math.max(0, Number(context?.compressedMessages ?? 0));
  const showCompressedBadge = Boolean(compressedCount > 0 || context?.historyCompressed);

  return (
    <div
      ref={wrapRef}
      className={`chat-send-ring-wrap${compact ? ' chat-send-ring-wrap--compact' : ''}${className ? ` ${className}` : ''}`}
      data-tone={summary.tone}
      onMouseEnter={scheduleOpen}
      onMouseLeave={scheduleClose}
      /* WCAG 2.1.1：React 的 onFocus/onBlur 冒泡（focusin/focusout），发送 / 停止键是独立可聚焦按钮，
         Tab 进入即延迟开卡、移出即延迟关闭；与 hover 共用同一对调度器，互不破坏 150/180ms 防抖。
         发送键禁用态是 aria-disabled 而非原生 disabled，空闲且输入为空时仍可聚焦（WHTEST-983） */
      onFocus={scheduleOpen}
      onBlur={scheduleClose}
    >
      <Progress
        className="chat-send-ring-progress"
        type="circle"
        percent={summary.percent}
        size={compact ? 36 : 38}
        /* strokeWidth 是 viewBox(100) 单位：5 在 38px 实际渲染 ≈1.9px，对齐原设计 2px 环厚 */
        strokeWidth={5}
        showInfo={false}
        strokeColor="var(--ctx-ring-fill)"
        railColor="var(--ctx-ring-track)"
        aria-label={copy.progressAria}
      />

      {/* WHTEST-984：悬浮卡是 role="tooltip" 的只读提示而非 dialog，aria-haspopup 也没有 tooltip 枚举值，
          声明 dialog 会让读屏把发送 / 停止键误播成「可打开对话框」（停止键的动作是停止生成）。
          开卡状态只用标准 disclosure 语义：aria-expanded + 开卡时 aria-describedby 关联卡片。 */}
      {sending ? (
        <Button
          className="is-stopping"
          htmlType="button"
          title={stopLabel}
          aria-label={stopLabel}
          aria-expanded={cardOpen}
          aria-describedby={cardOpen ? cardId : undefined}
          onClick={() => {
            closeImmediately();
            onStop();
          }}
          variant="text"
          color="primary"
        >
          <StopIcon />
        </Button>
      ) : (
        <Button
          className="chat-send-circle-btn"
          htmlType="button"
          title={sendLabel}
          aria-label={sendLabel}
          aria-expanded={cardOpen}
          aria-describedby={cardOpen ? cardId : undefined}
          /* 不用原生 disabled：禁用态被 Tab 跳过会让键盘用户永远打不开悬浮卡（WHTEST-983） */
          aria-disabled={!canSend}
          onClick={() => {
            if (!canSend) {
              /* 禁用态激活：收起悬浮卡避免与提示重叠，给出输入提示而不是静默无响应 */
              closeImmediately();
              showBlockedHint();
              return;
            }
            closeImmediately();
            onSend();
          }}
          variant="solid"
          color="primary"
        >
          <Send size={14} />
        </Button>
      )}

      {blockedHint && !canSend && !sending && !cardOpen ? (
        <span className="chat-send-blocked-hint" role="status">
          {copy.blockedHint}
        </span>
      ) : null}

      {cardOpen && context && typeof document !== 'undefined'
        ? createPortal(
            <Card
              ref={cardRef}
              id={cardId}
              className="chat-ctx-hovercard"
              data-tone={summary.tone}
              role="tooltip"
              aria-label={copy.title}
              onMouseEnter={scheduleOpen}
              onMouseLeave={scheduleClose}
              style={{
                position: 'fixed',
                left: pos ? pos.left : 0,
                top: pos ? pos.top : 0,
                zIndex: 'var(--z-inline-overlay)',
                visibility: pos ? 'visible' : 'hidden',
              }}
            >
              <div className="chat-ctx-hovercard-head">
                <span className="chat-ctx-hovercard-title">{copy.title}</span>
                <span className="chat-ctx-hovercard-pct">{summary.percent}%</span>
              </div>
              <div className="chat-ctx-hovercard-bar" role="presentation">
                <i style={{ width: `${summary.percent}%` }} />
              </div>
              <div className="chat-ctx-hovercard-ratio">
                <span>{summary.ratioText}</span>
                <span>{copy.fragments(context.enabledCount, context.totalCount)}</span>
              </div>

              {visibleGroups.length > 0 ? (
                <div className="chat-ctx-hovercard-groups">
                  {visibleGroups.map((group) => (
                    <div className="chat-ctx-hovercard-group" key={group.id}>
                      <span className="chat-ctx-hovercard-group-label">{group.label}</span>
                      <span className="chat-ctx-hovercard-group-val">{group.groupTokensK}K</span>
                    </div>
                  ))}
                </div>
              ) : null}

              {telemetry.visible ? (
                <div className="chat-ctx-telemetry">
                  <div className="chat-ctx-telemetry-head">
                    <span className="chat-ctx-telemetry-title">{copy.telemetryTitle}</span>
                    <span className="chat-ctx-telemetry-meta">
                      {telemetry.requests > 0
                        ? copy.callsCount(telemetry.requests, telemetry.toolCalls)
                        : copy.sessionTotals}
                    </span>
                  </div>
                  <div className="chat-ctx-metrics">
                    <div className="chat-ctx-metric">
                      <span className="chat-ctx-metric-label">{copy.speedLabel}</span>
                      <span className="chat-ctx-metric-val">{telemetry.speedPrimary}</span>
                      {telemetry.speedAvg !== null ? (
                        <span className="chat-ctx-metric-sub">
                          {copy.speedAvg(formatTokenSpeed(telemetry.speedAvg))}
                        </span>
                      ) : null}
                    </div>
                    <div
                      className={`chat-ctx-metric${telemetry.cacheHit ? ' is-positive' : ''}`}
                    >
                      <span className="chat-ctx-metric-label">{copy.cacheLabel}</span>
                      <span className="chat-ctx-metric-val">{telemetry.cacheRateText}</span>
                      <span className="chat-ctx-metric-sub">
                        {telemetry.cacheReadText
                          ? copy.cacheHitSub(telemetry.cacheReadText, telemetry.cacheWriteText)
                          : telemetry.cacheWriteText
                            ? copy.cacheWriteOnly(telemetry.cacheWriteText)
                            : copy.cacheMiss}
                      </span>
                    </div>
                    <div className="chat-ctx-metric">
                      <span className="chat-ctx-metric-label">{copy.ttftLabel}</span>
                      <span className="chat-ctx-metric-val">{telemetry.ttftText}</span>
                      {telemetry.durationText ? (
                        <span className="chat-ctx-metric-sub">
                          {copy.durationSub(telemetry.durationText)}
                        </span>
                      ) : null}
                    </div>
                    <div className="chat-ctx-metric">
                      <span className="chat-ctx-metric-label">{copy.ioLabel}</span>
                      <span className="chat-ctx-metric-val">{telemetry.inOutText}</span>
                      <span className="chat-ctx-metric-sub">
                        {telemetry.uncachedTokensText
                          ? copy.uncachedSub(telemetry.uncachedTokensText)
                          : copy.totalSub(telemetry.totalTokensText)}
                      </span>
                    </div>
                  </div>
                </div>
              ) : null}

              {showCompressedBadge ? (
                <div className="chat-ctx-hovercard-foot">
                  <span className="chat-ctx-hovercard-badge">
                    {compressedCount > 0 ? copy.compressedCount(compressedCount) : copy.compressed}
                  </span>
                </div>
              ) : null}
            </Card>,
            document.body,
          )
        : null}
    </div>
  );
}
