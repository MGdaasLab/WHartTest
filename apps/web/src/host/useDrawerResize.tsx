/**
 * 全平台抽屉统一拖拽调宽 Hook 与左边缘拖拽手柄组件。
 * - 左边缘指针拖拽（支持 Pointer Capture、双击还原默认宽度、键盘 Arrow/Home/End/Enter 调整）；
 * - 最大宽度统一限制为当前视口宽度的 2/3，并随窗口 resize 自动收敛；
 * - 拖拽结束当帧屏蔽背景误触关闭。
 */
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTheme, type Language } from './ThemeProvider';
import {
  clampDrawerWidthValue,
  computeDraggedDrawerWidth,
  computeDrawerMaxWidth,
  computeKeyboardDrawerWidth,
  DRAWER_DEFAULT_MIN_WIDTH,
  DRAWER_MOBILE_BREAKPOINT,
} from './drawerResizeMath';

export interface UseDrawerResizeOptions {
  /** 默认宽度（px）。 */
  defaultWidth: number;
  /** 最小宽度（px）。 */
  minWidth?: number;
  /** 持久化 localStorage 键名；不传则仅在当前组件生命周期内生效。 */
  storageKey?: string;
  /** 抽屉当前是否打开；关闭时自动收尾拖拽状态。 */
  active?: boolean;
}

export interface DrawerResizeController {
  width: number;
  minWidth: number;
  maxWidth: number;
  resizing: boolean;
  drawerStyle: React.CSSProperties;
  resetWidth: () => void;
  /** 正在拖拽或刚结束拖拽当帧返回 true，供遮罩点击关闭逻辑忽略误触。 */
  shouldIgnoreBackdropClick: () => boolean;
  resizerProps: {
    ref: React.RefObject<HTMLDivElement>;
    'aria-valuemin': number;
    'aria-valuemax': number;
    'aria-valuenow': number;
    onPointerDown: (event: React.PointerEvent<HTMLDivElement>) => void;
    onPointerMove: (event: React.PointerEvent<HTMLDivElement>) => void;
    onPointerUp: (event: React.PointerEvent<HTMLDivElement>) => void;
    onPointerCancel: (event: React.PointerEvent<HTMLDivElement>) => void;
    onClick: (event: React.MouseEvent<HTMLDivElement>) => void;
    onDoubleClick: (event: React.MouseEvent<HTMLDivElement>) => void;
    onKeyDown: (event: React.KeyboardEvent<HTMLDivElement>) => void;
  };
}

const RESIZER_COPY: Record<Language, string> = {
  zh: '拖拽调整抽屉宽度（双击恢复默认宽度）',
  en: 'Drag to resize drawer width (double-click to reset)',
};

function currentViewportWidth(): number {
  return typeof window === 'undefined' ? 1440 : window.innerWidth;
}

function readStoredWidth(
  storageKey: string | undefined,
  defaultWidth: number,
  minWidth: number,
  viewportWidth: number,
): number {
  if (!storageKey || typeof window === 'undefined') {
    return clampDrawerWidthValue(defaultWidth, minWidth, viewportWidth);
  }
  try {
    const raw = window.localStorage.getItem(storageKey);
    const parsed = raw === null ? Number.NaN : Number.parseFloat(raw);
    if (!Number.isFinite(parsed)) {
      return clampDrawerWidthValue(defaultWidth, minWidth, viewportWidth);
    }
    return clampDrawerWidthValue(parsed, minWidth, viewportWidth);
  } catch {
    return clampDrawerWidthValue(defaultWidth, minWidth, viewportWidth);
  }
}

function writeStoredWidth(
  storageKey: string | undefined,
  width: number,
  minWidth: number,
  viewportWidth: number,
): void {
  if (!storageKey || typeof window === 'undefined') return;
  try {
    const clamped = clampDrawerWidthValue(width, minWidth, viewportWidth);
    window.localStorage.setItem(storageKey, String(clamped));
  } catch {
    /* localStorage 不可用时仅在当前会话生效 */
  }
}

export function useDrawerResize({
  defaultWidth,
  minWidth = DRAWER_DEFAULT_MIN_WIDTH,
  storageKey,
  active = true,
}: UseDrawerResizeOptions): DrawerResizeController {
  const [viewportWidth, setViewportWidth] = useState<number>(currentViewportWidth);
  const [width, setWidth] = useState<number>(() =>
    readStoredWidth(storageKey, defaultWidth, minWidth, currentViewportWidth()),
  );
  const [resizing, setResizing] = useState(false);

  const resizerRef = useRef<HTMLDivElement>(null);
  const resizingRef = useRef(false);
  const dragRef = useRef<{ pointerId: number; startX: number; startWidth: number } | null>(null);
  const suppressBackdropClickRef = useRef(false);
  const suppressTimerRef = useRef<number | null>(null);

  const clearSuppressTimer = useCallback(() => {
    if (suppressTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(suppressTimerRef.current);
      suppressTimerRef.current = null;
    }
  }, []);

  const endResize = useCallback(
    (suppressClick = false) => {
      const drag = dragRef.current;
      const el = resizerRef.current;
      dragRef.current = null;
      if (el && drag) {
        try {
          if (el.hasPointerCapture(drag.pointerId)) el.releasePointerCapture(drag.pointerId);
        } catch {
          /* 指针已失效时忽略 */
        }
      }
      if (resizingRef.current) {
        resizingRef.current = false;
        setResizing(false);
        if (typeof document !== 'undefined') {
          document.body.style.userSelect = '';
          document.body.style.cursor = '';
        }
      }
      if (suppressClick && typeof window !== 'undefined') {
        suppressBackdropClickRef.current = true;
        clearSuppressTimer();
        suppressTimerRef.current = window.setTimeout(() => {
          suppressTimerRef.current = null;
          suppressBackdropClickRef.current = false;
        }, 0);
      }
    },
    [clearSuppressTimer],
  );

  useEffect(() => {
    if (resizing) return;
    writeStoredWidth(storageKey, width, minWidth, viewportWidth);
  }, [storageKey, width, minWidth, viewportWidth, resizing]);

  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const onViewportResize = () => {
      const nextViewport = currentViewportWidth();
      setViewportWidth(nextViewport);
      setWidth((prev) => clampDrawerWidthValue(prev, minWidth, nextViewport));
    };
    window.addEventListener('resize', onViewportResize);
    return () => window.removeEventListener('resize', onViewportResize);
  }, [minWidth]);

  useEffect(() => {
    if (!active) endResize(false);
  }, [active, endResize]);

  useEffect(() => {
    if (!resizing || typeof window === 'undefined') return undefined;
    const finish = () => endResize(true);
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', finish);
    window.addEventListener('blur', finish);
    return () => {
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      window.removeEventListener('blur', finish);
    };
  }, [resizing, endResize]);

  useEffect(
    () => () => {
      clearSuppressTimer();
      endResize(false);
    },
    [clearSuppressTimer, endResize],
  );

  const onPointerDown = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (event.pointerType === 'mouse' && event.button !== 0) return;
      const vp = currentViewportWidth();
      if (vp <= DRAWER_MOBILE_BREAKPOINT) return;
      event.preventDefault();
      event.stopPropagation();
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        /* 合成指针事件无真实捕获时回退 window 监听 */
      }
      dragRef.current = { pointerId: event.pointerId, startX: event.clientX, startWidth: width };
      resizingRef.current = true;
      setResizing(true);
      if (typeof document !== 'undefined') {
        document.body.style.userSelect = 'none';
        document.body.style.cursor = 'col-resize';
      }
    },
    [width],
  );

  const onPointerMove = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      const drag = dragRef.current;
      if (!drag || drag.pointerId !== event.pointerId) return;
      event.preventDefault();
      event.stopPropagation();
      const vp = currentViewportWidth();
      setViewportWidth(vp);
      setWidth(computeDraggedDrawerWidth(drag.startWidth, drag.startX, event.clientX, minWidth, vp));
    },
    [minWidth],
  );

  const onPointerUp = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (dragRef.current?.pointerId !== event.pointerId) return;
      event.stopPropagation();
      endResize(true);
    },
    [endResize],
  );

  const onPointerCancel = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      if (dragRef.current?.pointerId !== event.pointerId) return;
      event.stopPropagation();
      endResize(true);
    },
    [endResize],
  );

  const onClick = useCallback((event: React.MouseEvent<HTMLDivElement>) => {
    event.stopPropagation();
  }, []);

  const resetWidth = useCallback(() => {
    const vp = currentViewportWidth();
    setViewportWidth(vp);
    setWidth(clampDrawerWidthValue(defaultWidth, minWidth, vp));
  }, [defaultWidth, minWidth]);

  const onDoubleClick = useCallback(
    (event: React.MouseEvent<HTMLDivElement>) => {
      event.preventDefault();
      event.stopPropagation();
      resetWidth();
    },
    [resetWidth],
  );

  const onKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLDivElement>) => {
      const vp = currentViewportWidth();
      const next = computeKeyboardDrawerWidth(event.key, event.shiftKey, width, defaultWidth, minWidth, vp);
      if (next === null) return;
      event.preventDefault();
      event.stopPropagation();
      setViewportWidth(vp);
      setWidth(next);
    },
    [width, defaultWidth, minWidth],
  );

  const shouldIgnoreBackdropClick = useCallback(
    () => resizingRef.current || suppressBackdropClickRef.current,
    [],
  );

  const maxWidth = computeDrawerMaxWidth(viewportWidth, minWidth);

  return {
    width,
    minWidth,
    maxWidth,
    resizing,
    drawerStyle: { '--drawer-width': `${width}px` } as React.CSSProperties,
    resetWidth,
    shouldIgnoreBackdropClick,
    resizerProps: {
      ref: resizerRef,
      'aria-valuemin': minWidth,
      'aria-valuemax': maxWidth,
      'aria-valuenow': width,
      onPointerDown,
      onPointerMove,
      onPointerUp,
      onPointerCancel,
      onClick,
      onDoubleClick,
      onKeyDown,
    },
  };
}

export function DrawerResizer({
  resize,
  ariaLabel,
}: {
  resize: DrawerResizeController;
  ariaLabel?: string;
}) {
  const { language } = useTheme();
  const label = ariaLabel ?? RESIZER_COPY[language];
  return (
    <div
      className="drawer-resizer"
      role="separator"
      aria-orientation="vertical"
      tabIndex={0}
      aria-label={label}
      title={label}
      {...resize.resizerProps}
    />
  );
}
