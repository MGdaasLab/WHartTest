import { useCallback, useRef } from 'react';
import type React from 'react';
import {
  computePinScroll,
  createStickyScrollState,
  onContainerScroll,
  onForcePin,
  onUserDownwardIntent,
  onUserUpwardIntent,
  type ScrollMetrics,
  type StickyScrollState,
} from './chatAutoScroll';

function readMetrics(el: HTMLElement): ScrollMetrics {
  return {
    scrollTop: el.scrollTop,
    scrollHeight: el.scrollHeight,
    clientHeight: el.clientHeight,
  };
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable;
}

export interface StickyBottomScrollHandlers {
  onScroll: React.UIEventHandler<HTMLElement>;
  onWheel: React.WheelEventHandler<HTMLElement>;
  onTouchStart: React.TouchEventHandler<HTMLElement>;
  onTouchMove: React.TouchEventHandler<HTMLElement>;
  onKeyDown: React.KeyboardEventHandler<HTMLElement>;
}

/**
 * 为流式消息容器提供不与用户抢滚动权的吸底自动跟随钩子。
 * 返回：
 * - `handlers`：直接展开到滚动容器 DOM 元素上；
 * - `pinIfSticky()`：在布局更新后调用，仅当仍处于吸底态时平滑对齐底部；
 * - `forcePin()`：在切换会话、发起新一轮提问等显式时机调用，恢复吸底。
 */
export function useStickyBottomScroll(
  scrollRef: React.RefObject<HTMLElement | null>,
): {
  handlers: StickyBottomScrollHandlers;
  pinIfSticky: () => void;
  forcePin: () => void;
  releaseSticky: () => void;
} {
  const stateRef = useRef<StickyScrollState>(createStickyScrollState(true));
  const lastTouchYRef = useRef<number | null>(null);

  const onScroll = useCallback<React.UIEventHandler<HTMLElement>>((event) => {
    const el = scrollRef.current ?? event.currentTarget;
    stateRef.current = onContainerScroll(stateRef.current, readMetrics(el));
  }, [scrollRef]);

  const onWheel = useCallback<React.WheelEventHandler<HTMLElement>>((event) => {
    const el = scrollRef.current ?? event.currentTarget;
    if (event.deltaY < 0) {
      stateRef.current = onUserUpwardIntent(stateRef.current);
    } else if (event.deltaY > 0) {
      stateRef.current = onUserDownwardIntent(stateRef.current, readMetrics(el));
    }
  }, [scrollRef]);

  const onTouchStart = useCallback<React.TouchEventHandler<HTMLElement>>((event) => {
    lastTouchYRef.current = event.touches[0]?.clientY ?? null;
  }, []);

  const onTouchMove = useCallback<React.TouchEventHandler<HTMLElement>>((event) => {
    const currentY = event.touches[0]?.clientY;
    const prevY = lastTouchYRef.current;
    if (typeof currentY !== 'number') return;
    lastTouchYRef.current = currentY;
    if (prevY === null) return;
    // 手指向下滑动（clientY 增大）表示向上浏览历史消息，立即解除吸底。
    if (currentY > prevY + 2) {
      stateRef.current = onUserUpwardIntent(stateRef.current);
    } else if (currentY < prevY - 2) {
      const el = scrollRef.current ?? event.currentTarget;
      stateRef.current = onUserDownwardIntent(stateRef.current, readMetrics(el));
    }
  }, [scrollRef]);

  const onKeyDown = useCallback<React.KeyboardEventHandler<HTMLElement>>((event) => {
    if (isEditableTarget(event.target)) return;
    if (event.key === 'ArrowUp' || event.key === 'PageUp' || event.key === 'Home') {
      stateRef.current = onUserUpwardIntent(stateRef.current);
    } else if (event.key === 'End') {
      const el = scrollRef.current ?? event.currentTarget;
      stateRef.current = onUserDownwardIntent(stateRef.current, readMetrics(el));
    }
  }, [scrollRef]);

  const pinIfSticky = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const { shouldScroll, targetTop, nextState } = computePinScroll(stateRef.current, readMetrics(el));
    stateRef.current = nextState;
    if (shouldScroll) {
      el.scrollTop = targetTop;
    }
  }, [scrollRef]);

  const forcePin = useCallback(() => {
    stateRef.current = onForcePin(stateRef.current);
    const el = scrollRef.current;
    if (!el) return;
    const { shouldScroll, targetTop, nextState } = computePinScroll(stateRef.current, readMetrics(el));
    stateRef.current = nextState;
    if (shouldScroll) {
      el.scrollTop = targetTop;
    }
  }, [scrollRef]);

  const releaseSticky = useCallback(() => {
    stateRef.current = onUserUpwardIntent(stateRef.current);
  }, []);

  return {
    handlers: {
      onScroll,
      onWheel,
      onTouchStart,
      onTouchMove,
      onKeyDown,
    },
    pinIfSticky,
    forcePin,
    releaseSticky,
  };
}
