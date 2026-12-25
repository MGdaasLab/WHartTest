/**
 * 单行省略 + 悬停 / 键盘聚焦显示全文（WHTEST-1176）：截断判定在零依赖叶子 chatEllipsis.ts。
 * 提示方式沿用对话页已有的「role=tooltip 的原生 Popover 悬浮卡」（与轮次导轨的悬停预览同一做法）：
 * 走 Top Layer，不会被省略容器的 overflow 裁掉，在原生 <dialog> 里也照常浮在弹窗之上；
 * 原生 title 只作不支持 Popover 时的兜底。
 */
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { computeAnchoredPopoverPosition } from './chatContextRing';
import { isTextTruncated } from './chatEllipsis';

const TIP_MIN_WIDTH = 180;
const TIP_MAX_WIDTH = 440;
const TIP_VIEWPORT_EDGE = 8;
const TIP_GAP = 6;

export function ChatEllipsisText({ text, className = '' }: { text: string; className?: string }) {
  const tipId = useId();
  const anchorRef = useRef<HTMLSpanElement>(null);
  const tipRef = useRef<HTMLSpanElement>(null);
  const [open, setOpen] = useState(false);
  /** 未测量完成前为 null：首帧不显示，避免跳到左上角。 */
  const [pos, setPos] = useState<{ top: number; left: number; width: number } | null>(null);
  /** 文字此刻是否被省略号截断（实测滚动宽度 vs 可见宽度，随容器宽度变化重测）。 */
  const [truncated, setTruncated] = useState(false);

  const measure = useCallback(() => {
    const anchor = anchorRef.current;
    if (anchor) setTruncated(isTextTruncated(anchor.scrollWidth, anchor.clientWidth));
  }, []);

  useLayoutEffect(() => {
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    if (anchorRef.current) observer.observe(anchorRef.current);
    return () => observer.disconnect();
  }, [measure, text]);

  const show = () => {
    // 文字没有被截断就不弹：全文已经看得见，不打扰。
    if (!truncated) return;
    setOpen(true);
  };
  const hide = () => setOpen(false);

  // Esc 先收起提示卡，不连带关掉外层弹窗（hint 型 Popover 自己不响应 Esc）：提示卡开着时拦下这一次 Esc。
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      hide();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [open]);

  useLayoutEffect(() => {
    const tip = tipRef.current;
    if (!open || !tip) return;
    if (typeof tip.showPopover === 'function' && !tip.matches(':popover-open')) {
      tip.showPopover();
    }
    const anchor = anchorRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const width = Math.min(
      Math.max(rect.width, TIP_MIN_WIDTH),
      window.innerWidth - TIP_VIEWPORT_EDGE * 2,
      TIP_MAX_WIDTH,
    );
    // 先把宽度落到提示卡上再量高度：长文案会按这个宽度折行，先量后设会让高度算少、卡片压到文字上。
    tip.style.width = width + 'px';
    const next = computeAnchoredPopoverPosition(
      rect,
      width,
      tip.offsetHeight,
      window.innerWidth,
      window.innerHeight,
      TIP_GAP,
      TIP_VIEWPORT_EDGE,
    );
    setPos({ top: next.top, left: next.left, width });
    return () => {
      if (typeof tip.hidePopover === 'function' && tip.matches(':popover-open')) tip.hidePopover();
    };
  }, [open, text]);

  return (
    <span
      ref={anchorRef}
      className={'chat-ellipsis' + (className ? ' ' + className : '')}
      tabIndex={truncated ? 0 : undefined}
      title={truncated ? text : undefined}
      data-truncated={truncated ? 'true' : undefined}
      aria-describedby={open ? tipId : undefined}
      onMouseEnter={show}
      onMouseLeave={hide}
      onFocus={show}
      onBlur={hide}
    >
      {text}
      <span
        ref={tipRef}
        id={tipId}
        role="tooltip"
        className="chat-ellipsis-tip"
        {...({ popover: 'hint' } as Record<string, string>)}
        style={{
          position: 'fixed',
          inset: 'auto',
          top: pos ? pos.top : 0,
          left: pos ? pos.left : 0,
          width: pos ? pos.width : undefined,
          visibility: open && pos ? 'visible' : 'hidden',
        }}
      >
        {text}
      </span>
    </span>
  );
}
