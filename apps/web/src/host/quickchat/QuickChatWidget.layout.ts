import type React from 'react';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { Language } from '../ThemeProvider';
import { groupChatSessions, type ChatSessionGroup } from '../../pages/chat/chatTime';
import type { ChatSessionDetail } from '../../pages/chat/ChatPage.types';
import {
  QUICK_CHAT_FAB_RESET_EVENT,
  type QuickChatConfig,
} from '../../pages/settings/panes/quickchat/QuickChat.api';
import type { QuickChatCopy } from './QuickChatWidget.copy';
import {
  clampDrawerWidthValue,
  computeDraggedDrawerWidth,
  computeDrawerDefaultWidth,
  computeDrawerMaxWidth,
  computeKeyboardDrawerWidth,
  DRAWER_MOBILE_BREAKPOINT,
} from '../drawerResizeMath';

export const QUICK_CHAT_WIDTH_KEY = 'wharttest.quickchatWidth.v4';
/**
 * v3 键记录的是旧默认（视口 2/3，打开即最大宽）下的结果：升版 v4 后整体忽略，
 * 让所有既有用户按新默认（视口 40%，触底最小宽）重新拿一次宽度，之后再拖以 v4 记。
 */
export const QUICK_CHAT_WIDTH_LEGACY_KEY = 'wharttest.quickchatWidth.v3';
export const DRAWER_MIN_WIDTH = 500;
export const NARROW_DRAWER_THRESHOLD = 750;

/** 无存储偏好时的默认宽度 = 视口 40%（随屏幕缩放、触底最小宽），不再打开即最大宽度。 */
export function drawerDefaultWidth(): number {
  const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
  return clampDrawerWidth(computeDrawerDefaultWidth(viewport, DRAWER_MIN_WIDTH));
}

/** 覆盖插件抽屉时只比它宽一点，不把对话抽屉推到接近全屏。 */
export const PLUGIN_DRAWER_WIDTH_DELTA = 32;

/** 上层对话抽屉 = 插件里最宽可见抽屉 + 一小段宽度差。 */
export function drawerOverlayWidth(pluginWidth = 0): number {
  const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
  if (viewport <= DRAWER_MOBILE_BREAKPOINT) return viewport;
  if (!(pluginWidth > 0)) return 0;
  return Math.min(
    viewport,
    Math.max(Math.round(pluginWidth) + PLUGIN_DRAWER_WIDTH_DELTA, DRAWER_MIN_WIDTH),
  );
}

/** PluginIframe 把插件实测抽屉宽度写到根节点，供快捷对话读取。 */
export function readPluginOverlayWidth(): number {
  if (typeof document === 'undefined') return 0;
  const raw = document.querySelector<HTMLElement>("[data-plugin-overlay-open='true']")?.dataset
    .pluginOverlayWidth;
  const width = Number(raw);
  return Number.isFinite(width) && width > 0 ? width : 0;
}

export function drawerMaxWidth(): number {
  const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
  return computeDrawerMaxWidth(viewport, DRAWER_MIN_WIDTH);
}

export function clampDrawerWidth(value: number): number {
  const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
  return clampDrawerWidthValue(value, DRAWER_MIN_WIDTH, viewport);
}

export function readStoredDrawerWidth(): number {
  try {
    const raw = window.localStorage.getItem(QUICK_CHAT_WIDTH_KEY);
    const parsed = raw === null ? Number.NaN : Number.parseFloat(raw);
    if (!Number.isFinite(parsed)) {
      // v4 无有效值：按新默认（视口 40%）取，并清掉 v3 的旧偏好（已整体忽略，留着只会误导）。
      try {
        window.localStorage.removeItem(QUICK_CHAT_WIDTH_LEGACY_KEY);
      } catch {
        /* 清理旧键失败不影响取默认值 */
      }
      return drawerDefaultWidth();
    }
    return clampDrawerWidth(parsed);
  } catch {
    return drawerDefaultWidth();
  }
}

export function writeStoredDrawerWidth(value: number): void {
  try {
    window.localStorage.setItem(QUICK_CHAT_WIDTH_KEY, String(Math.round(clampDrawerWidth(value))));
  } catch {
    /* localStorage 不可用时仅在当前会话内生效 */
  }
}

const QUICK_CHAT_FAB_POS_KEY = 'wharttest.quickchatFabPos.v1';
const FAB_EDGE_GAP = 12;
const FAB_DRAG_THRESHOLD = 4;
const FAB_KEYBOARD_STEP = 16;

export interface FabOffset {
  right: number;
  bottom: number;
}

const FAB_DEFAULT_OFFSET: FabOffset = { right: 24, bottom: 24 };

export function clampFabOffset(offset: FabOffset, width = 44, height = 44): FabOffset {
  const safeW = Number.isFinite(width) && width > 0 ? width : 44;
  const safeH = Number.isFinite(height) && height > 0 ? height : 44;
  const viewportW = typeof window === 'undefined' ? 1440 : window.innerWidth;
  const viewportH = typeof window === 'undefined' ? 900 : window.innerHeight;
  const maxRight = Math.max(FAB_EDGE_GAP, viewportW - safeW - FAB_EDGE_GAP);
  const maxBottom = Math.max(FAB_EDGE_GAP, viewportH - safeH - FAB_EDGE_GAP);
  return {
    right: Math.round(Math.min(Math.max(offset.right, FAB_EDGE_GAP), maxRight)),
    bottom: Math.round(Math.min(Math.max(offset.bottom, FAB_EDGE_GAP), maxBottom)),
  };
}

function readStoredFabOffset(): FabOffset {
  try {
    const raw = window.localStorage.getItem(QUICK_CHAT_FAB_POS_KEY);
    if (!raw) return clampFabOffset(FAB_DEFAULT_OFFSET);
    const parsed = JSON.parse(raw) as Partial<FabOffset> | null;
    if (
      parsed &&
      typeof parsed === 'object' &&
      typeof parsed.right === 'number' &&
      Number.isFinite(parsed.right) &&
      typeof parsed.bottom === 'number' &&
      Number.isFinite(parsed.bottom)
    ) {
      return clampFabOffset({ right: parsed.right, bottom: parsed.bottom });
    }
    return clampFabOffset(FAB_DEFAULT_OFFSET);
  } catch {
    return clampFabOffset(FAB_DEFAULT_OFFSET);
  }
}

function writeStoredFabOffset(offset: FabOffset): void {
  try {
    window.localStorage.setItem(QUICK_CHAT_FAB_POS_KEY, JSON.stringify(offset));
  } catch {
    /* localStorage 不可用时仅在当前会话内生效 */
  }
}

function clearStoredFabOffset(): void {
  try {
    window.localStorage.removeItem(QUICK_CHAT_FAB_POS_KEY);
  } catch {
    /* localStorage 不可用时忽略 */
  }
}

export function groupSessions(
  sessions: ChatSessionDetail[],
  language: Language,
  _t: QuickChatCopy,
  nowMs?: number,
): ChatSessionGroup<ChatSessionDetail>[] {
  return groupChatSessions(sessions, language, nowMs);
}

/** 管理抽屉宽度拖拽与悬浮入口按钮拖拽/键盘移动及视口收敛。 */
export function useQuickChatLayout({
  visible,
  panelOpen,
  setPanelOpen,
  config,
  language,
  t,
  onPanelClosed,
}: {
  visible: boolean;
  panelOpen: boolean;
  setPanelOpen: React.Dispatch<React.SetStateAction<boolean>>;
  config: QuickChatConfig | null;
  language: Language;
  t: QuickChatCopy;
  onPanelClosed: () => void;
}) {
  const [drawerWidth, setDrawerWidth] = useState<number>(readStoredDrawerWidth);
  const [resizing, setResizing] = useState(false);
  const [entering, setEntering] = useState(false);
  // 覆盖插件内抽屉只改本次展示宽度，不改写用户普通宽度偏好。
  const [pluginOverlayExpanded, setPluginOverlayExpanded] = useState(false);
  const [pluginOverlayWidth, setPluginOverlayWidth] = useState(0);

  const resizerRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ pointerId: number; startX: number; startWidth: number } | null>(null);
  const fabRef = useRef<HTMLButtonElement>(null);
  const [fabOffset, setFabOffset] = useState<FabOffset>(readStoredFabOffset);
  const fabOffsetRef = useRef<FabOffset>(fabOffset);
  fabOffsetRef.current = fabOffset;
  const [fabDragging, setFabDragging] = useState(false);
  const [fabAnnouncement, setFabAnnouncement] = useState('');
  const fabDragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    startRight: number;
    startBottom: number;
    width: number;
    height: number;
    moved: boolean;
  } | null>(null);
  const suppressFabClickRef = useRef(false);
  const suppressFabClickTimerRef = useRef<number | null>(null);
  const announceTimerRef = useRef<number | null>(null);
  const onPanelClosedRef = useRef(onPanelClosed);
  onPanelClosedRef.current = onPanelClosed;

  useEffect(() => {
    if (panelOpen) setEntering(true);
  }, [panelOpen]);

  // 插件内已有抽屉时再打开对话：按插件抽屉实测宽度小幅加宽，不改写用户普通宽度偏好。
  useEffect(() => {
    const pluginWidth = panelOpen && typeof document !== 'undefined' ? readPluginOverlayWidth() : 0;
    setPluginOverlayExpanded(pluginWidth > 0);
    setPluginOverlayWidth(pluginWidth);
  }, [panelOpen]);
  const overlayDrawerWidth = pluginOverlayExpanded
    ? drawerOverlayWidth(pluginOverlayWidth)
    : drawerWidth;
  useEffect(() => {
    if (resizing) return;
    writeStoredDrawerWidth(drawerWidth);
  }, [drawerWidth, resizing]);

  const announceFabMove = useCallback((message: string) => {
    setFabAnnouncement(message);
    if (announceTimerRef.current !== null) window.clearTimeout(announceTimerRef.current);
    announceTimerRef.current = window.setTimeout(() => {
      announceTimerRef.current = null;
      setFabAnnouncement('');
    }, 1000);
  }, []);

  const reclampFab = useCallback(() => {
    const el = fabRef.current;
    if (!el) return;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return;
    setFabOffset((prev) => {
      const next = clampFabOffset(prev, rect.width, rect.height);
      if (next.right === prev.right && next.bottom === prev.bottom) return prev;
      fabOffsetRef.current = next;
      return next;
    });
  }, []);

  const endFabDrag = useCallback(
    (announce = true) => {
      const drag = fabDragRef.current;
      const el = fabRef.current;
      fabDragRef.current = null;
      if (el && drag) {
        try {
          if (el.hasPointerCapture(drag.pointerId)) el.releasePointerCapture(drag.pointerId);
        } catch {
          /* 指针已失效时忽略 */
        }
      }
      setFabDragging(false);
      document.body.style.userSelect = '';
      if (!drag) return;
      if (drag.moved) {
        writeStoredFabOffset(fabOffsetRef.current);
        suppressFabClickRef.current = true;
        if (suppressFabClickTimerRef.current !== null) {
          window.clearTimeout(suppressFabClickTimerRef.current);
        }
        suppressFabClickTimerRef.current = window.setTimeout(() => {
          suppressFabClickTimerRef.current = null;
          suppressFabClickRef.current = false;
        }, 0);
        if (announce) announceFabMove(t.fabMoved);
      }
    },
    [announceFabMove, t.fabMoved],
  );

  const endResize = useCallback(() => {
    const drag = dragRef.current;
    const el = resizerRef.current;
    dragRef.current = null;
    if (el) {
      if (drag) {
        try {
          if (el.hasPointerCapture(drag.pointerId)) el.releasePointerCapture(drag.pointerId);
        } catch {
          /* 指针已失效时忽略 */
        }
      }
      if (document.activeElement === el) el.blur();
    }
    setResizing(false);
    document.body.style.userSelect = '';
    document.body.style.cursor = '';
  }, []);

  useEffect(() => {
    const onViewportResize = () => {
      setDrawerWidth((prev) => clampDrawerWidth(prev));
      reclampFab();
    };
    window.addEventListener('resize', onViewportResize);
    return () => window.removeEventListener('resize', onViewportResize);
  }, [reclampFab]);

  const fabShape = config?.selectedAvatar.shape;
  const fabAvatarId = config?.selectedAvatar.id;
  const fabAvatarSize = config?.selectedAvatar.size;
  const fabAvatarWidth = config?.selectedAvatar.width;
  const fabAvatarHeight = config?.selectedAvatar.height;
  const fabMode = config?.mode;

  useEffect(() => {
    if (!visible || fabMode !== 'floating' || panelOpen) return;
    const frame = window.requestAnimationFrame(reclampFab);
    return () => window.cancelAnimationFrame(frame);
  }, [
    visible,
    fabMode,
    panelOpen,
    fabShape,
    fabAvatarId,
    fabAvatarSize,
    fabAvatarWidth,
    fabAvatarHeight,
    language,
    reclampFab,
  ]);

  useEffect(() => {
    const onResetFab = () => {
      clearStoredFabOffset();
      const rect = fabRef.current?.getBoundingClientRect();
      const next =
        rect && rect.width > 0 && rect.height > 0
          ? clampFabOffset(FAB_DEFAULT_OFFSET, rect.width, rect.height)
          : clampFabOffset(FAB_DEFAULT_OFFSET);
      fabOffsetRef.current = next;
      setFabOffset(next);
    };
    window.addEventListener(QUICK_CHAT_FAB_RESET_EVENT, onResetFab);
    return () => window.removeEventListener(QUICK_CHAT_FAB_RESET_EVENT, onResetFab);
  }, []);

  useEffect(
    () => () => {
      const drag = dragRef.current;
      const el = resizerRef.current;
      dragRef.current = null;
      if (el && drag && el.hasPointerCapture(drag.pointerId)) el.releasePointerCapture(drag.pointerId);
      const fabDrag = fabDragRef.current;
      const fabEl = fabRef.current;
      fabDragRef.current = null;
      if (fabEl && fabDrag) {
        try {
          if (fabEl.hasPointerCapture(fabDrag.pointerId)) fabEl.releasePointerCapture(fabDrag.pointerId);
        } catch {
          /* 指针已失效时忽略 */
        }
      }
      if (suppressFabClickTimerRef.current !== null) {
        window.clearTimeout(suppressFabClickTimerRef.current);
      }
      if (announceTimerRef.current !== null) {
        window.clearTimeout(announceTimerRef.current);
      }
      document.body.style.userSelect = '';
      document.body.style.cursor = '';
    },
    [],
  );

  useEffect(() => {
    if (!resizing) return;
    const finish = () => endResize();
    window.addEventListener('pointerup', finish);
    window.addEventListener('pointercancel', finish);
    window.addEventListener('blur', finish);
    return () => {
      window.removeEventListener('pointerup', finish);
      window.removeEventListener('pointercancel', finish);
      window.removeEventListener('blur', finish);
    };
  }, [resizing, endResize]);

  useEffect(() => {
    if (panelOpen) {
      endFabDrag(false);
    } else {
      endResize();
      onPanelClosedRef.current();
    }
  }, [panelOpen, endFabDrag, endResize]);

  const onResizePointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    if (typeof window !== 'undefined' && window.innerWidth <= DRAWER_MOBILE_BREAKPOINT) return;
    event.preventDefault();
    event.stopPropagation();
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      /* 合成指针事件无真实捕获时回退 window 监听 */
    }
    const startWidth = pluginOverlayExpanded ? drawerOverlayWidth(pluginOverlayWidth) : drawerWidth;
    if (pluginOverlayExpanded) {
      // 用户开始手动调宽后，覆盖宽度转为新的普通偏好宽度。
      setDrawerWidth(startWidth);
      setPluginOverlayExpanded(false);
    }
    dragRef.current = { pointerId: event.pointerId, startX: event.clientX, startWidth };
    setEntering(false);
    setResizing(true);
    document.body.style.userSelect = 'none';
    document.body.style.cursor = 'col-resize';
  };

  const onResizePointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    event.preventDefault();
    event.stopPropagation();
    const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
    setDrawerWidth(
      computeDraggedDrawerWidth(drag.startWidth, drag.startX, event.clientX, DRAWER_MIN_WIDTH, viewport),
    );
  };

  const onResizePointerEnd = (event: React.PointerEvent<HTMLDivElement>) => {
    if (dragRef.current?.pointerId !== event.pointerId) return;
    event.stopPropagation();
    endResize();
  };

  const onResizeKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const viewport = typeof window === 'undefined' ? 1440 : window.innerWidth;
    const next = computeKeyboardDrawerWidth(
      event.key,
      event.shiftKey,
      overlayDrawerWidth,
      drawerDefaultWidth(),
      DRAWER_MIN_WIDTH,
      viewport,
    );
    if (next === null) return;
    if (pluginOverlayExpanded) {
      // 键盘调宽后，覆盖宽度同样转为新的普通偏好宽度。
      setPluginOverlayExpanded(false);
      setDrawerWidth(next);
    }
    event.preventDefault();
    event.stopPropagation();
  };

  const onFabPointerDown = (event: React.PointerEvent<HTMLButtonElement>) => {
    if (event.button !== 0) return;
    const el = event.currentTarget;
    const rect = el.getBoundingClientRect();
    const base = clampFabOffset(fabOffsetRef.current, rect.width, rect.height);
    fabDragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      startRight: base.right,
      startBottom: base.bottom,
      width: rect.width,
      height: rect.height,
      moved: false,
    };
    try {
      el.setPointerCapture(event.pointerId);
    } catch {
      /* 部分合成事件场景不支持 Pointer Capture */
    }
  };

  const onFabPointerMove = (event: React.PointerEvent<HTMLButtonElement>) => {
    const drag = fabDragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const dx = event.clientX - drag.startX;
    const dy = event.clientY - drag.startY;
    if (!drag.moved) {
      if (Math.hypot(dx, dy) < FAB_DRAG_THRESHOLD) return;
      drag.moved = true;
      setFabDragging(true);
      document.body.style.userSelect = 'none';
    }
    event.preventDefault();
    const next = clampFabOffset(
      { right: drag.startRight - dx, bottom: drag.startBottom - dy },
      drag.width,
      drag.height,
    );
    fabOffsetRef.current = next;
    setFabOffset(next);
  };

  const onFabPointerEnd = (event: React.PointerEvent<HTMLButtonElement>) => {
    if (fabDragRef.current?.pointerId !== event.pointerId) return;
    endFabDrag();
  };

  const onFabKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    const step = event.shiftKey ? FAB_KEYBOARD_STEP * 3 : FAB_KEYBOARD_STEP;
    let deltaRight = 0;
    let deltaBottom = 0;
    let announcement = '';

    if (event.key === 'ArrowLeft') {
      deltaRight = step;
      announcement = t.fabMovedLeft;
    } else if (event.key === 'ArrowRight') {
      deltaRight = -step;
      announcement = t.fabMovedRight;
    } else if (event.key === 'ArrowUp') {
      deltaBottom = step;
      announcement = t.fabMovedUp;
    } else if (event.key === 'ArrowDown') {
      deltaBottom = -step;
      announcement = t.fabMovedDown;
    } else {
      return;
    }

    event.preventDefault();
    const rect = event.currentTarget.getBoundingClientRect();
    const next = clampFabOffset(
      {
        right: fabOffsetRef.current.right + deltaRight,
        bottom: fabOffsetRef.current.bottom + deltaBottom,
      },
      rect.width,
      rect.height,
    );
    fabOffsetRef.current = next;
    setFabOffset(next);
    writeStoredFabOffset(next);
    announceFabMove(announcement);
  };

  const onFabClick = () => {
    if (suppressFabClickRef.current) {
      suppressFabClickRef.current = false;
      if (suppressFabClickTimerRef.current !== null) {
        window.clearTimeout(suppressFabClickTimerRef.current);
        suppressFabClickTimerRef.current = null;
      }
      return;
    }
    setPanelOpen((prev) => !prev);
  };

  const resetDrawerWidth = () => {
    setPluginOverlayExpanded(false);
    setDrawerWidth(drawerDefaultWidth());
  };

  return {
    drawerWidth: overlayDrawerWidth,
    drawerWidthLimit: pluginOverlayExpanded ? drawerOverlayWidth(pluginOverlayWidth) : drawerMaxWidth(),
    pluginOverlayExpanded,
    resizing,
    entering,
    setEntering,
    resizerRef,
    onResizePointerDown,
    onResizePointerMove,
    onResizePointerEnd,
    onResizeKeyDown,
    resetDrawerWidth,
    fabRef,
    fabOffset,
    fabDragging,
    fabAnnouncement,
    endFabDrag,
    onFabPointerDown,
    onFabPointerMove,
    onFabPointerEnd,
    onFabKeyDown,
    onFabClick,
  };
}
