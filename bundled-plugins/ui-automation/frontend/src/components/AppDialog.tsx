import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Button, Modal, type ModalProps } from 'antd';
import { useHost } from '../hooks/useHost';
import { dialogCopy } from '../i18n/dialog';
import './AppDialog.css';

export interface AppDialogProps {
  /** 是否打开。关闭时由 Ant Design Modal 归还焦点并卸载内容。 */
  open: boolean;
  /** 用户关闭弹窗（Esc / 关闭按钮，以及允许时的遮罩点击）时调用；父组件据此把 open 置为 false。 */
  onClose: () => void;
  title: React.ReactNode;
  size?: 'sm' | 'md' | 'lg';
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
  /** 是否允许 Esc 关闭；默认允许，busy 时强制禁止。嵌套弹窗由业务层关外层键盘。 */
  keyboard?: boolean;
  /** 需要初始焦点的控件加 data-autofocus；破坏性操作把它放在「取消」上。 */
  children: React.ReactNode;
  footer?: React.ReactNode;
}

const SIZE_CLASS: Record<NonNullable<AppDialogProps['size']>, string> = {
  sm: 'modal--sm',
  md: '',
  lg: 'modal--lg',
};

const SIZE_WIDTH: Record<NonNullable<AppDialogProps['size']>, number> = {
  sm: 420,
  md: 560,
  lg: 760,
};

const KEYBOARD_MOVE_STEP = 16;
const DRAG_THRESHOLD_PX = 4;

interface DialogPos {
  left: number;
  top: number;
}

function clampDialogPos(dialog: HTMLElement, left: number, top: number): DialogPos {
  const maxLeft = Math.max(0, window.innerWidth - dialog.offsetWidth);
  const maxTop = Math.max(0, window.innerHeight - dialog.offsetHeight);
  return {
    left: Math.round(Math.max(0, Math.min(left, maxLeft))),
    top: Math.round(Math.max(0, Math.min(top, maxTop))),
  };
}

/**
 * 基于 Ant Design Modal 的模态弹窗基座：支持按住标题栏拖动（附无障碍方向键手柄）、
 * 一键最大化全屏 / 还原（或双击标题栏）、Esc 与点击遮罩关闭，以及关闭后自动归还焦点；
 * closeOnBackdrop={false} 时只禁遮罩关闭（一次性明文）。
 */
export function AppDialog({
  open,
  onClose,
  title,
  size = 'md',
  className = '',
  busy = false,
  closeOnBackdrop = true,
  hideClose = false,
  keyboard = true,
  children,
  footer,
}: AppDialogProps) {
  const { lang: language } = useHost();
  const t = dialogCopy(language);
  const contentRef = useRef<HTMLDivElement | null>(null);
  const [maximized, setMaximized] = useState(false);
  const [pos, setPos] = useState<DialogPos | null>(null);
  const [dragging, setDragging] = useState(false);
  const [liveNotice, setLiveNotice] = useState('');

  const onCloseRef = useRef(onClose);
  const busyRef = useRef(busy);
  const noticeTimerRef = useRef<number | null>(null);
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
    noticeTimerRef.current = window.setTimeout(() => setLiveNotice(''), 1000);
  }, []);

  const resetInteraction = useCallback(() => {
    setMaximized(false);
    setPos(null);
    setDragging(false);
    dragSessionRef.current = null;
  }, []);

  const getModalElement = useCallback(() => {
    const modal = contentRef.current?.closest('.ant-modal');
    return modal instanceof HTMLElement ? modal : null;
  }, []);

  const focusInitialControl = useCallback(() => {
    const root = contentRef.current;
    if (!root) return;
    const target =
      root.querySelector<HTMLElement>('[data-autofocus], [autofocus]') ??
      root.querySelector<HTMLElement>(
        '.ant-modal-body input:not([disabled]):not([type="hidden"]), .ant-modal-body select:not([disabled]), .ant-modal-body textarea:not([disabled]), .ant-modal-body button:not([disabled]), .ant-modal-footer button:not([disabled])',
      );
    target?.focus();
  }, []);

  useEffect(
    () => () => {
      if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
    },
    [],
  );

  useEffect(() => {
    if (!open) resetInteraction();
  }, [open, resetInteraction]);

  // 视口尺寸变化时重新收敛已拖动的坐标，防止弹窗脱出可视区域。
  useEffect(() => {
    if (!open || !pos || maximized) return undefined;
    const onResize = () => {
      const dialog = getModalElement();
      if (!dialog) return;
      setPos((prev) => (prev ? clampDialogPos(dialog, prev.left, prev.top) : prev));
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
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
    const control = targetEl?.closest('button, input, select, textarea, a');
    if (control && !control.classList.contains('modal-drag-btn')) return;
    const modal = event.currentTarget.closest('.ant-modal');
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
    const modal = event.currentTarget.closest('.ant-modal');
    if (!(modal instanceof HTMLElement)) return;

    if (!session.moved) {
      const dist = Math.hypot(event.clientX - session.startX, event.clientY - session.startY);
      if (dist < DRAG_THRESHOLD_PX) return;
      session.moved = true;
      setDragging(true);
    }
    setPos(clampDialogPos(modal, event.clientX - session.offsetX, event.clientY - session.offsetY));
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
    if (event.key === 'ArrowLeft') dx = -KEYBOARD_MOVE_STEP;
    else if (event.key === 'ArrowRight') dx = KEYBOARD_MOVE_STEP;
    else if (event.key === 'ArrowUp') dy = -KEYBOARD_MOVE_STEP;
    else if (event.key === 'ArrowDown') dy = KEYBOARD_MOVE_STEP;
    else return;

    event.preventDefault();
    const modal = event.currentTarget.closest('.ant-modal');
    if (!(modal instanceof HTMLElement)) return;
    const rect = modal.getBoundingClientRect();
    const baseLeft = pos ? pos.left : rect.left;
    const baseTop = pos ? pos.top : rect.top;
    setPos(clampDialogPos(modal, baseLeft + dx, baseTop + dy));
    announce(t.dialogMoved);
  };

  const dialogClasses = [
    'modal',
    SIZE_CLASS[size],
    'app-dialog',
    maximized ? 'is-maximized' : '',
    pos && !maximized ? 'is-positioned' : '',
    dragging ? 'is-dragging' : '',
    className,
  ]
    .filter(Boolean)
    .join(' ');

  const inlineStyle: React.CSSProperties = maximized
    ? {
        position: 'fixed',
        inset: 0,
        margin: 0,
        width: '100%',
        maxWidth: '100%',
        height: '100dvh',
        maxHeight: '100dvh',
      }
    : pos
      ? {
          position: 'fixed',
          left: `${pos.left}px`,
          top: `${pos.top}px`,
          margin: 0,
          maxWidth: 'calc(100vw - 32px)',
        }
      : { maxWidth: 'calc(100vw - 32px)' };

  const modalRender: NonNullable<ModalProps['modalRender']> = (node) => (
    <div className="app-dialog-render" ref={contentRef}>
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
        if (targetEl?.closest('button, input, select, textarea, a')) return;
        toggleMaximized();
      }}
    >
      <span className="app-dialog-title">{title}</span>
      <div className="modal-header-actions">
        {!maximized ? (
          <Button
            aria-label={t.dragDialogAria}
            title={t.dragDialogTitle}
            onKeyDown={onHandleKeyDown}
            variant="text"
          >
            <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
              <circle cx="5.5" cy="4.5" r="1" fill="currentColor" />
              <circle cx="10.5" cy="4.5" r="1" fill="currentColor" />
              <circle cx="5.5" cy="8" r="1" fill="currentColor" />
              <circle cx="10.5" cy="8" r="1" fill="currentColor" />
              <circle cx="5.5" cy="11.5" r="1" fill="currentColor" />
              <circle cx="10.5" cy="11.5" r="1" fill="currentColor" />
            </svg>
          </Button>
        ) : null}
        <Button
          aria-label={maximized ? t.restoreDialog : t.maximizeDialog}
          aria-pressed={maximized}
          title={maximized ? t.restoreDialog : t.maximizeDialog}
          onClick={toggleMaximized}
          variant="text"
        >
          {maximized ? (
            <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
              <path
                d="M5.5 3.5h7v7h-2m-7-5h7v7h-7z"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.35"
                strokeLinejoin="round"
              />
            </svg>
          ) : (
            <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true">
              <rect
                x="3"
                y="3"
                width="10"
                height="10"
                rx="1.5"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.35"
              />
            </svg>
          )}
        </Button>
        {hideClose ? null : (
          <Button
            aria-label={t.close}
            title={t.close}
            disabled={busy}
            onClick={requestClose}
            variant="text"
          >
            <svg width="15" height="15" viewBox="0 0 15 15" fill="none" xmlns="http://www.w3.org/2000/svg">
              <path
                d="M11.25 3.75L3.75 11.25"
                stroke="currentColor"
                strokeWidth="1.125"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              <path
                d="M3.75 3.75L11.25 11.25"
                stroke="currentColor"
                strokeWidth="1.125"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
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
      width={maximized ? '100%' : SIZE_WIDTH[size]}
      centered={pos === null && !maximized}
      closable={false}
      footer={footer ?? null}
      mask={{ closable: !busy && closeOnBackdrop }}
      keyboard={keyboard && !busy}
      destroyOnHidden
      modalRender={modalRender}
      onCancel={requestClose}
      afterOpenChange={(nextOpen) => {
        if (nextOpen) window.requestAnimationFrame(focusInitialControl);
        else resetInteraction();
      }}
      classNames={{
        header: 'modal-header app-dialog-header',
        title: 'app-dialog-title-wrapper',
        body: 'modal-body',
        footer: 'modal-footer',
        container: 'app-dialog-container',
      }}
    >
      {children}
    </Modal>
  );
}
