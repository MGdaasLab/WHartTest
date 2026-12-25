/**
 * 消息流左侧轮次导航轨道（Turn Scrubber / Timeline Rail）。
 * - 每个圆点对应一轮对话（用户提问 + AI 回复）或一次主会话主动唤醒推送；
 * - 悬停 / 键盘聚焦时在圆点右侧浮出轻量预览卡（WCAG 1.4.13：可 Esc 取消、可悬停阅读、不抢焦点）；
 * - 点击圆点直接平滑定位到目标轮次；若目标尚在未加载的更早历史页，自动触发跨页拉取后直达。
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import type React from 'react';
import { createPortal } from 'react-dom';
import type { Language } from '../../host';
import type { ChatTurnIndexItem } from './ChatPage.types';
import { TURN_RAIL_MIN_TURNS, computeTurnPopoverPosition } from './chatTurnRailUtils';
import './ChatTurnRail.css';

interface TurnRailCopy {
  navAria: string;
  proactiveTag: string;
  proactiveDefaultTitle: string;
  imageOnlyTitle: (count: number) => string;
  turnFallbackTitle: (index: number) => string;
  awaitingReply: string;
  counter: (index: number, total: number) => string;
  loadEarlierHint: string;
  jumpingHint: string;
  dotAria: (index: number, total: number, title: string, proactive: boolean) => string;
}

const TURN_RAIL_COPY: Record<Language, TurnRailCopy> = {
  zh: {
    navAria: '对话轮次导航',
    proactiveTag: '主动推送',
    proactiveDefaultTitle: '定时 / 事件主动推送',
    imageOnlyTitle: (count) => (count > 1 ? `[图片 ×${count}]` : '[图片]'),
    turnFallbackTitle: (index) => `第 ${index} 轮对话`,
    awaitingReply: '等待回复…',
    counter: (index, total) => `${index} / ${total}`,
    loadEarlierHint: '点击加载并跳转',
    jumpingHint: '正在加载历史…',
    dotAria: (index, total, title, proactive) =>
      `${proactive ? '主动推送 · ' : ''}第 ${index} / ${total} 轮：${title}`,
  },
  en: {
    navAria: 'Conversation turns navigation',
    proactiveTag: 'Proactive',
    proactiveDefaultTitle: 'Proactive update',
    imageOnlyTitle: (count) => (count > 1 ? `[${count} images]` : '[Image]'),
    turnFallbackTitle: (index) => `Turn ${index}`,
    awaitingReply: 'Awaiting reply…',
    counter: (index, total) => `${index} of ${total}`,
    loadEarlierHint: 'Click to load & jump',
    jumpingHint: 'Loading history…',
    dotAria: (index, total, title, proactive) =>
      `${proactive ? 'Proactive · ' : ''}Turn ${index} of ${total}: ${title}`,
  },
};

export interface ChatTurnRailProps {
  turns: readonly ChatTurnIndexItem[];
  totalTurns: number;
  activeTurnId: string | null;
  loadedMessageIds: ReadonlySet<string>;
  jumpingTurnId: string | null;
  language: Language;
  onSelectTurn: (turn: ChatTurnIndexItem) => void;
}

interface PreviewState {
  turn: ChatTurnIndexItem;
  anchorEl: HTMLAnchorElement;
}

const OPEN_INTENT_MS = 70;
const CLOSE_GRACE_MS = 120;

export function ChatTurnRail({
  turns,
  totalTurns,
  activeTurnId,
  loadedMessageIds,
  jumpingTurnId,
  language,
  onSelectTurn,
}: ChatTurnRailProps) {
  const copy = TURN_RAIL_COPY[language] ?? TURN_RAIL_COPY.zh;
  const hovercardId = useId();
  const trackRef = useRef<HTMLDivElement>(null);
  const dotRefs = useRef<Map<string, HTMLAnchorElement>>(new Map());
  const cardRef = useRef<HTMLDivElement>(null);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);
  const previewRef = useRef<PreviewState | null>(null);

  const [preview, setPreview] = useState<PreviewState | null>(null);
  const [coords, setCoords] = useState<{ left: number; top: number } | null>(null);
  previewRef.current = preview;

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

  const hidePreview = useCallback(() => {
    clearTimers();
    setPreview(null);
  }, [clearTimers]);

  const scheduleHide = useCallback(() => {
    clearTimers();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      setPreview(null);
    }, CLOSE_GRACE_MS);
  }, [clearTimers]);

  const showPreviewFor = useCallback(
    (turn: ChatTurnIndexItem, anchorEl: HTMLAnchorElement, immediate: boolean) => {
      clearTimers();
      // 已经展开浮卡时连续滑过相邻圆点采用 0ms 切换，首次悬停留 70ms 防止划过误闪。
      if (immediate || previewRef.current !== null) {
        setPreview({ turn, anchorEl });
        return;
      }
      openTimerRef.current = window.setTimeout(() => {
        openTimerRef.current = null;
        setPreview({ turn, anchorEl });
      }, OPEN_INTENT_MS);
    },
    [clearTimers],
  );

  // 保持当前预览引用的轮次数据在流式更新后同步刷新，或在切会话后立即收起。
  useEffect(() => {
    setPreview((prev) => {
      if (!prev) return null;
      const latest = turns.find((item) => item.id === prev.turn.id);
      if (!latest) return null;
      return latest === prev.turn ? prev : { ...prev, turn: latest };
    });
  }, [turns]);

  useEffect(() => () => clearTimers(), [clearTimers]);

  // 当前高亮圆点滑出轨道可视区时，自动将其温和滚动回轨道视野中。
  useEffect(() => {
    if (!activeTurnId) return;
    const dot = dotRefs.current.get(activeTurnId);
    const track = trackRef.current;
    if (!dot || !track || track.scrollHeight <= track.clientHeight) return;
    const dotTop = dot.offsetTop;
    const dotBottom = dotTop + dot.offsetHeight;
    const viewTop = track.scrollTop + 20;
    const viewBottom = track.scrollTop + track.clientHeight - 20;
    if (dotTop < viewTop || dotBottom > viewBottom) {
      dot.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    }
  }, [activeTurnId]);

  // 同步原生 Popover 的 light-dismiss / Escape 关闭事件，避免 React 状态与 Top Layer 脱节。
  useEffect(() => {
    const card = cardRef.current;
    if (!card) return undefined;
    const onToggle = (event: Event) => {
      const toggleEvt = event as Event & { newState?: string };
      if (toggleEvt.newState === 'closed' && previewRef.current !== null) {
        clearTimers();
        setPreview(null);
      }
    };
    card.addEventListener('toggle', onToggle);
    return () => card.removeEventListener('toggle', onToggle);
  }, [clearTimers]);

  // WCAG 1.4.13：按 Escape 立即关闭悬停预览卡，且不移动指针或键盘焦点。
  useEffect(() => {
    if (!preview) return undefined;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        hidePreview();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [preview, hidePreview]);

  // 使用原生 Popover Top Layer（降级为 fixed Portal）并计算视口安全坐标。
  useLayoutEffect(() => {
    const card = cardRef.current;
    if (!preview || !card) {
      if (card && typeof card.hidePopover === 'function') {
        try {
          if (card.matches(':popover-open')) card.hidePopover();
        } catch {
          /* ignore */
        }
      }
      setCoords(null);
      return undefined;
    }

    if (typeof card.showPopover === 'function') {
      try {
        if (!card.matches(':popover-open')) card.showPopover();
      } catch {
        /* fallback to portal fixed positioning */
      }
    }

    const updatePosition = () => {
      if (!preview.anchorEl.isConnected) {
        hidePreview();
        return;
      }
      const anchorRect = preview.anchorEl.getBoundingClientRect();
      const cardRect = card.getBoundingClientRect();
      const cardWidth = cardRect.width > 0 ? cardRect.width : Math.min(320, window.innerWidth - 80);
      const cardHeight = cardRect.height > 0 ? cardRect.height : 120;
      setCoords(
        computeTurnPopoverPosition(
          anchorRect,
          cardWidth,
          cardHeight,
          window.innerWidth,
          window.innerHeight,
        ),
      );
    };

    updatePosition();
    const track = trackRef.current;
    window.addEventListener('resize', updatePosition);
    track?.addEventListener('scroll', updatePosition, { passive: true });
    return () => {
      window.removeEventListener('resize', updatePosition);
      track?.removeEventListener('scroll', updatePosition);
    };
  }, [preview, hidePreview]);

  const resolveTitle = useCallback(
    (turn: ChatTurnIndexItem): string => {
      if (turn.title) return turn.title;
      if (turn.kind === 'proactive') return copy.proactiveDefaultTitle;
      if ((turn.imageCount ?? 0) > 0) return copy.imageOnlyTitle(turn.imageCount ?? 1);
      return copy.turnFallbackTitle(turn.index);
    },
    [copy],
  );

  const handleDotKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLAnchorElement>, idx: number) => {
      let nextIdx = -1;
      if (event.key === 'ArrowDown') {
        nextIdx = Math.min(turns.length - 1, idx + 1);
      } else if (event.key === 'ArrowUp') {
        nextIdx = Math.max(0, idx - 1);
      } else if (event.key === 'Home') {
        nextIdx = 0;
      } else if (event.key === 'End') {
        nextIdx = turns.length - 1;
      } else if (event.key === ' ') {
        event.preventDefault();
        onSelectTurn(turns[idx]);
        return;
      } else {
        return;
      }
      event.preventDefault();
      const nextTurn = turns[nextIdx];
      if (!nextTurn) return;
      const nextEl = dotRefs.current.get(nextTurn.id);
      if (nextEl) {
        nextEl.focus();
        showPreviewFor(nextTurn, nextEl, true);
      }
    },
    [turns, onSelectTurn, showPreviewFor],
  );

  if (turns.length < TURN_RAIL_MIN_TURNS) return null;

  const previewTurn = preview?.turn ?? null;
  const previewLoaded = previewTurn ? loadedMessageIds.has(previewTurn.id) : true;
  const previewJumping = Boolean(previewTurn && jumpingTurnId === previewTurn.id);
  const effectiveTotal = Math.max(totalTurns, turns[turns.length - 1]?.index ?? turns.length);

  const hovercardNode = (
    <div
      ref={cardRef}
      id={hovercardId}
      role="tooltip"
      {...({ popover: 'hint' } as Record<string, string>)}
      className={`chat-turn-hovercard${previewTurn ? ' is-open' : ''}${
        previewTurn?.kind === 'proactive' ? ' is-proactive' : ''
      }`}
      style={
        coords
          ? { left: `${coords.left}px`, top: `${coords.top}px` }
          : { left: '-9999px', top: '-9999px' }
      }
      onMouseEnter={clearTimers}
      onMouseLeave={scheduleHide}
    >
      {previewTurn ? (
        <>
          {previewTurn.kind === 'proactive' ? (
            <div className="chat-turn-hovercard-kicker">
              <span className="chat-turn-hovercard-kicker-dot" aria-hidden="true" />
              <span>{copy.proactiveTag}</span>
            </div>
          ) : null}
          <div className="chat-turn-hovercard-title">{resolveTitle(previewTurn)}</div>
          <div
            className={`chat-turn-hovercard-preview${previewTurn.preview ? '' : ' is-empty'}`}
          >
            {previewTurn.preview || copy.awaitingReply}
          </div>
          <div className="chat-turn-hovercard-foot">
            <span className="chat-turn-hovercard-count">
              {copy.counter(previewTurn.index, effectiveTotal)}
              {previewJumping ? (
                <span className="chat-turn-hovercard-hint"> · {copy.jumpingHint}</span>
              ) : !previewLoaded ? (
                <span className="chat-turn-hovercard-hint"> · {copy.loadEarlierHint}</span>
              ) : null}
            </span>
            {previewTurn.time ? (
              <span className="chat-turn-hovercard-time">{previewTurn.time}</span>
            ) : null}
          </div>
        </>
      ) : null}
    </div>
  );

  return (
    <>
      <nav className="chat-turn-rail" aria-label={copy.navAria}>
        <div className="chat-turn-rail-track" ref={trackRef}>
          {turns.map((turn, idx) => {
            const isCurrent = turn.id === activeTurnId;
            const isPreviewed = previewTurn?.id === turn.id;
            const isLoaded = loadedMessageIds.has(turn.id);
            const isJumping = jumpingTurnId === turn.id;
            const isProactive = turn.kind === 'proactive';
            const titleText = resolveTitle(turn);
            return (
              <a
                key={turn.id}
                ref={(node) => {
                  if (node) dotRefs.current.set(turn.id, node);
                  else dotRefs.current.delete(turn.id);
                }}
                href={`#chat-msg-${turn.id}`}
                className={`chat-turn-dot${isCurrent ? ' is-current' : ''}${
                  isPreviewed ? ' is-previewed' : ''
                }${isProactive ? ' is-proactive' : ''}${!isLoaded ? ' is-unloaded' : ''}${
                  isJumping ? ' is-jumping' : ''
                }`}
                aria-current={isCurrent ? 'true' : undefined}
                aria-label={copy.dotAria(turn.index, effectiveTotal, titleText, isProactive)}
                aria-describedby={isPreviewed ? hovercardId : undefined}
                onMouseEnter={(event) => showPreviewFor(turn, event.currentTarget, false)}
                onMouseLeave={scheduleHide}
                onFocus={(event) => showPreviewFor(turn, event.currentTarget, true)}
                onBlur={scheduleHide}
                onKeyDown={(event) => handleDotKeyDown(event, idx)}
                onClick={(event) => {
                  event.preventDefault();
                  onSelectTurn(turn);
                }}
              >
                <span className="chat-turn-dot-mark" aria-hidden="true" />
              </a>
            );
          })}
        </div>
      </nav>
      {typeof document !== 'undefined' ? createPortal(hovercardNode, document.body) : null}
    </>
  );
}
