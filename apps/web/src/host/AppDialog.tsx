import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Button, Modal, type ModalProps } from "antd";
import { useTheme } from "./ThemeProvider";
import { shellCopy } from "./i18n";
import "./AppDialog.css";
import { GripVertical, Maximize, Minimize, X } from "lucide-react";
import { AppIcon } from "../components/icon/AppIcon";

export interface AppDialogProps {
  /** 是否打开。关闭时由 Ant Design Modal 归还焦点并卸载内容。 */
  open: boolean;
  /** 用户关闭弹窗（Esc / 关闭按钮，以及允许时的遮罩点击）时调用；父组件据此把 open 置为 false。 */
  onClose: () => void;
  title: React.ReactNode;
  size?: "sm" | "md" | "lg";
  /** 附加在 Modal 面板上的业务类名（如宽度或特定内容区排版微调）。 */
  className?: string;
  /** 提交中：拦截 Esc、遮罩点击与右上角关闭，避免请求进行到一半弹窗消失。 */
  busy?: boolean;
  /**
   * 点击遮罩是否关闭，默认 true。false 用于「明文只显示这一次」的弹窗（如 API 密钥签发态）：
   * 遮罩点击不关闭，防止误触后拿不回明文；Esc、右上角关闭与页脚按钮照常可关。
   */
  closeOnBackdrop?: boolean;
  /** 不渲染右上角关闭按钮（由页脚按钮统一关闭时使用）。 */
  hideClose?: boolean;
  /** 需要初始焦点的控件加 data-autofocus；破坏性操作把它放在「取消」上。 */
  children: React.ReactNode;
  footer?: React.ReactNode;
}

const SIZE_CLASS: Record<NonNullable<AppDialogProps["size"]>, string> = {
  sm: "modal--sm",
  md: "",
  lg: "modal--lg",
};

const SIZE_WIDTH: Record<NonNullable<AppDialogProps["size"]>, number> = {
  sm: 420,
  md: 560,
  lg: 760,
};

const DRAG_THRESHOLD_PX = 4;
const KEYBOARD_MOVE_STEP = 16;
const INITIAL_FOCUS_MAX_FRAMES = 30;

interface DialogPos {
  left: number;
  top: number;
}

function clampDialogPos(
  dialog: HTMLElement,
  left: number,
  top: number,
): DialogPos {
  const maxLeft = Math.max(0, window.innerWidth - dialog.offsetWidth);
  const maxTop = Math.max(0, window.innerHeight - dialog.offsetHeight);
  return {
    left: Math.round(Math.max(0, Math.min(left, maxLeft))),
    top: Math.round(Math.max(0, Math.min(top, maxTop))),
  };
}

/**
 * 基于 Ant Design Modal 的模态弹窗基座：支持按住标题栏拖动、
 * 一键最大化全屏 / 还原（或双击标题栏）、Esc 与点击遮罩关闭，以及关闭后自动归还焦点；
 * closeOnBackdrop={false} 时只禁遮罩关闭（一次性明文）。
 */
export function AppDialog({
  open,
  onClose,
  title,
  size = "md",
  className = "",
  busy = false,
  closeOnBackdrop = true,
  hideClose = false,
  children,
  footer,
}: AppDialogProps) {
  const { language } = useTheme();
  const t = shellCopy(language);
  const contentRef = useRef<HTMLDivElement | null>(null);
  const [maximized, setMaximized] = useState(false);
  const [pos, setPos] = useState<DialogPos | null>(null);
  const [dragging, setDragging] = useState(false);
  const [liveNotice, setLiveNotice] = useState("");

  const onCloseRef = useRef(onClose);
  const busyRef = useRef(busy);
  const noticeTimerRef = useRef<number | null>(null);
  const initialFocusPendingRef = useRef(false);
  const initialFocusFrameRef = useRef<number | null>(null);
  const dragSessionRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    offsetX: number;
    offsetY: number;
    moved: boolean;
  } | null>(null);

  onCloseRef.current = onClose;
  busyRef.current = busy;

  const announce = useCallback((text: string) => {
    setLiveNotice(text);
    if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
    noticeTimerRef.current = window.setTimeout(() => setLiveNotice(""), 1000);
  }, []);

  const resetInteraction = useCallback(() => {
    setMaximized(false);
    setPos(null);
    setDragging(false);
    dragSessionRef.current = null;
  }, []);

  const getModalElement = useCallback(() => {
    const modal = contentRef.current?.closest(".ant-modal");
    return modal instanceof HTMLElement ? modal : null;
  }, []);

  const initialFocusTarget = useCallback((): HTMLElement | null => {
    const root = contentRef.current;
    if (!root) return null;
    return (
      root.querySelector<HTMLElement>("[data-autofocus], [autofocus]") ??
      root.querySelector<HTMLElement>(
        '.ant-modal-body input:not([disabled]):not([type="hidden"]), .ant-modal-body select:not([disabled]), .ant-modal-body textarea:not([disabled]), .ant-modal-body button:not([disabled]), .ant-modal-footer button:not([disabled])',
      )
    );
  }, []);

  const focusInitialControl = useCallback(() => {
    const target = initialFocusTarget();
    if (!target) return false;
    initialFocusPendingRef.current = false;
    if (document.activeElement !== target) target.focus();
    const focused = document.activeElement === target;
    if (!focused) initialFocusPendingRef.current = true;
    return focused;
  }, [initialFocusTarget]);

  useEffect(
    () => () => {
      if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
    },
    [],
  );

  useEffect(() => {
    if (!open) resetInteraction();
  }, [open, resetInteraction]);

  /* rc-dialog 打开时会用焦点锁把首个可聚焦元素（标题栏的拖动 / 最大化 / 关闭按钮）聚焦，
   * 早于 afterOpenChange 的打开动画结束回调，造成标题栏闪一下高亮。布局阶段先聚焦初始控件，
   * 内容尚未渲染时逐帧重试；焦点锁随后发现焦点已在弹窗内便不会抢走。 */
  useLayoutEffect(() => {
    if (!open) {
      initialFocusPendingRef.current = false;
      return undefined;
    }
    initialFocusPendingRef.current = true;
    let attempts = 0;
    const attempt = () => {
      initialFocusFrameRef.current = null;
      if (!initialFocusPendingRef.current) return;
      if (focusInitialControl()) return;
      if (attempts >= INITIAL_FOCUS_MAX_FRAMES) {
        initialFocusPendingRef.current = false;
        return;
      }
      attempts += 1;
      initialFocusFrameRef.current = window.requestAnimationFrame(attempt);
    };
    attempt();
    return () => {
      if (initialFocusFrameRef.current !== null) {
        window.cancelAnimationFrame(initialFocusFrameRef.current);
        initialFocusFrameRef.current = null;
      }
    };
  }, [open, focusInitialControl]);

  // 视口尺寸变化时重新收敛已拖动的坐标，防止弹窗脱出可视区域。
  useEffect(() => {
    if (!open || !pos || maximized) return undefined;
    const onResize = () => {
      const dialog = getModalElement();
      if (!dialog) return;
      setPos((prev) =>
        prev ? clampDialogPos(dialog, prev.left, prev.top) : prev,
      );
    };
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [open, pos, maximized, getModalElement]);

  const requestClose = useCallback(() => {
    if (busyRef.current) return;
    onCloseRef.current();
  }, []);

  const toggleMaximized = () => {
    setMaximized((prev) => {
      const next = !prev;
      announce(next ? t.maximizeDialog : t.restoreDialog);
      return next;
    });
  };

  const onHeaderPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (maximized || event.button !== 0) return;
    const targetEl = event.target as HTMLElement | null;
    const control = targetEl?.closest("button, input, select, textarea, a");
    if (control) return;
    const modal = event.currentTarget.closest(".ant-modal");
    if (!(modal instanceof HTMLElement)) return;

    const rect = modal.getBoundingClientRect();
    dragSessionRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      offsetX: event.clientX - rect.left,
      offsetY: event.clientY - rect.top,
      moved: false,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const onHeaderPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const session = dragSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;
    if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
    const modal = event.currentTarget.closest(".ant-modal");
    if (!(modal instanceof HTMLElement)) return;

    if (!session.moved) {
      const dist = Math.hypot(
        event.clientX - session.startX,
        event.clientY - session.startY,
      );
      if (dist < DRAG_THRESHOLD_PX) return;
      session.moved = true;
      setDragging(true);
    }
    setPos(
      clampDialogPos(
        modal,
        event.clientX - session.offsetX,
        event.clientY - session.offsetY,
      ),
    );
  };

  const endDrag = () => {
    if (!dragSessionRef.current) return;
    const didMove = dragSessionRef.current.moved;
    dragSessionRef.current = null;
    setDragging(false);
    if (didMove) announce(t.dialogMoved);
  };

  const onHandleKeyDown = (event: React.KeyboardEvent<HTMLButtonElement>) => {
    if (maximized) return;
    let dx = 0;
    let dy = 0;
    if (event.key === "ArrowLeft") dx = -KEYBOARD_MOVE_STEP;
    else if (event.key === "ArrowRight") dx = KEYBOARD_MOVE_STEP;
    else if (event.key === "ArrowUp") dy = -KEYBOARD_MOVE_STEP;
    else if (event.key === "ArrowDown") dy = KEYBOARD_MOVE_STEP;
    else return;

    event.preventDefault();
    const modal = event.currentTarget.closest(".ant-modal");
    if (!(modal instanceof HTMLElement)) return;
    const rect = modal.getBoundingClientRect();
    const baseLeft = pos ? pos.left : rect.left;
    const baseTop = pos ? pos.top : rect.top;
    setPos(clampDialogPos(modal, baseLeft + dx, baseTop + dy));
    announce(t.dialogMoved);
  };

  const dialogClasses = [
    "modal",
    SIZE_CLASS[size],
    "app-dialog",
    maximized ? "is-maximized" : "",
    pos && !maximized ? "is-positioned" : "",
    dragging ? "is-dragging" : "",
    className,
  ]
    .filter(Boolean)
    .join(" ");

  const inlineStyle: React.CSSProperties = maximized
    ? {
        position: "fixed",
        inset: 0,
        margin: 0,
        width: "100%",
        maxWidth: "100%",
        height: "100dvh",
        maxHeight: "100dvh",
      }
    : pos
      ? {
          position: "fixed",
          left: `${pos.left}px`,
          top: `${pos.top}px`,
          margin: 0,
          maxWidth: "calc(100vw - 32px)",
        }
      : { maxWidth: "calc(100vw - 32px)" };

  const modalRender: NonNullable<ModalProps["modalRender"]> = (node) => (
    <div
      className="app-dialog-render"
      ref={contentRef}
      onFocusCapture={() => {
        if (!initialFocusPendingRef.current) return;
        // 初始控件尚未出现时保持等待；出现后若焦点锁已落到标题栏按钮，立即把焦点归位。
        if (!initialFocusTarget()) return;
        focusInitialControl();
      }}
    >
      {node}
      <div className="sr-only" aria-live="polite">
        {liveNotice}
      </div>
    </div>
  );

  const titleNode = (
    <div
      className="app-dialog-title-bar"
      onPointerDown={onHeaderPointerDown}
      onPointerMove={onHeaderPointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onLostPointerCapture={endDrag}
      onDoubleClick={(event) => {
        const targetEl = event.target as HTMLElement | null;
        if (targetEl?.closest("button, input, select, textarea, a")) return;
        toggleMaximized();
      }}
    >
      <span className="app-dialog-title">{title}</span>
      <div className="modal-header-actions">
        {/* 方向键手柄：键盘可聚焦；默认隐藏，键盘聚焦时可见。 */}
        <Button
          className="modal-drag-btn"
          aria-label={t.dragDialogAria}
          title={t.dragDialogTitle}
          onKeyDown={onHandleKeyDown}
          variant="text"
        >
          <AppIcon icon={GripVertical} size={14} />
        </Button>

        <Button
          aria-label={maximized ? t.restoreDialog : t.maximizeDialog}
          aria-pressed={maximized}
          title={maximized ? t.restoreDialog : t.maximizeDialog}
          onClick={toggleMaximized}
          variant="text"
        >
          {maximized ? <Minimize size={16} strokeWidth={2.55} /> : <Maximize size={16} strokeWidth={2.55} />}
        </Button>
        {hideClose ? null : (
          <Button
            aria-label={t.close}
            title={t.close}
            disabled={busy}
            onClick={requestClose}
            variant="text"
          >
            <X size={20} />
          </Button>
        )}
      </div>
    </div>
  );

  return (
    <Modal
      open={open}
      title={titleNode}
      className={dialogClasses}
      style={inlineStyle}
      width={maximized ? "100%" : SIZE_WIDTH[size]}
      centered={pos === null && !maximized}
      closable={false}
      footer={footer ?? null}
      mask={{ closable: !busy && closeOnBackdrop }}
      keyboard={!busy}
      destroyOnHidden
      modalRender={modalRender}
      onCancel={requestClose}
      afterOpenChange={(nextOpen) => {
        if (nextOpen) window.requestAnimationFrame(focusInitialControl);
        else resetInteraction();
      }}
      classNames={{
        header: "modal-header app-dialog-header",
        title: "app-dialog-title-wrapper",
        body: "modal-body",
        footer: "modal-footer",
        container: "app-dialog-container",
      }}
    >
      {children}
    </Modal>
  );
}
