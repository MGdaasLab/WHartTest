import {
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import { Modal, type ModalProps } from 'antd';
import './Dialog.css';

export interface AppDialogProps extends ModalProps {
  /** 是否允许拖拽标题栏移动位置，默认 true；需要提供 title。 */
  draggable?: boolean;
  /** 是否允许拖拽右下角调整大小，默认 true。 */
  resizable?: boolean;
  /** 弹窗高度；用户拖拽后的尺寸优先。 */
  height?: number | string;
}

interface DialogPosition {
  x: number;
  y: number;
}

interface DialogSize {
  width?: number | string;
  height?: number | string;
}

interface MeasuredDialogSize {
  width: number;
  height: number;
}

interface DragSession {
  pointerId: number;
  startX: number;
  startY: number;
  originX: number;
  originY: number;
  width: number;
  height: number;
}

interface ResizeSession {
  pointerId: number;
  startX: number;
  startY: number;
  originWidth: number;
  originHeight: number;
}

const MIN_WIDTH = 320;
const MIN_HEIGHT = 220;
const VIEWPORT_MARGIN = 32;

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

function clampDialogPosition(
  x: number,
  y: number,
  size: MeasuredDialogSize,
): DialogPosition {
  const maxX = Math.max(0, window.innerWidth - VIEWPORT_MARGIN - size.width);
  const maxY = Math.max(0, window.innerHeight - VIEWPORT_MARGIN - size.height);
  return {
    x: Math.round(clamp(x, 0, maxX)),
    y: Math.round(clamp(y, 0, maxY)),
  };
}

function modalElementFromEvent(
  event: ReactPointerEvent<HTMLElement>,
): HTMLElement | null {
  const element = event.currentTarget.closest('.ant-modal');
  return element instanceof HTMLElement ? element : null;
}

function measureDialog(modal: HTMLElement): MeasuredDialogSize {
  const rect = modal.getBoundingClientRect();
  return { width: rect.width, height: rect.height };
}

/** 统一弹窗封装：支持拖拽标题栏移动位置、拖拽右下角调整大小。 */
export function AppDialog({
  title,
  draggable = true,
  resizable = true,
  height,
  centered,
  className,
  style,
  width,
  open,
  modalRender,
  afterOpenChange,
  children,
  ...props
}: AppDialogProps) {
  const [position, setPosition] = useState<DialogPosition | null>(null);
  const [size, setSize] = useState<DialogSize | null>(null);

  const measuredSizeRef = useRef<MeasuredDialogSize | null>(null);
  const dragSessionRef = useRef<DragSession | null>(null);
  const resizeSessionRef = useRef<ResizeSession | null>(null);

  const resetInteraction = () => {
    setPosition(null);
    setSize(null);
    measuredSizeRef.current = null;
    dragSessionRef.current = null;
    resizeSessionRef.current = null;
  };

  // 视口变小时同步收敛已拖拽的位置，避免弹窗停在可视区域外。
  const hasPosition = position !== null;
  useEffect(() => {
    if (!open || !hasPosition) return undefined;
    const onWindowResize = () => {
      const measured = measuredSizeRef.current;
      if (!measured) return;
      setPosition((prev) => (prev ? clampDialogPosition(prev.x, prev.y, measured) : prev));
    };
    window.addEventListener('resize', onWindowResize);
    return () => window.removeEventListener('resize', onWindowResize);
  }, [open, hasPosition]);

  const onDragPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!draggable || event.button !== 0) return;
    if ((event.target as HTMLElement).closest('button, a, input, textarea, select')) return;

    const modal = modalElementFromEvent(event);
    if (!modal) return;

    const rect = modal.getBoundingClientRect();
    const measured = measureDialog(modal);
    measuredSizeRef.current = measured;
    dragSessionRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originX: Math.round(rect.left),
      originY: Math.round(rect.top),
      width: measured.width,
      height: measured.height,
    };
    setPosition({ x: Math.round(rect.left), y: Math.round(rect.top) });
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const onDragPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const session = dragSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;

    setPosition(
      clampDialogPosition(
        session.originX + event.clientX - session.startX,
        session.originY + event.clientY - session.startY,
        { width: session.width, height: session.height },
      ),
    );
  };

  const endDragSession = (event: ReactPointerEvent<HTMLDivElement>) => {
    const session = dragSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;
    dragSessionRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const onResizePointerDown = (event: ReactPointerEvent<HTMLSpanElement>) => {
    if (!resizable || event.button !== 0) return;

    const modal = modalElementFromEvent(event);
    if (!modal) return;

    const measured = measureDialog(modal);
    measuredSizeRef.current = measured;
    resizeSessionRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originWidth: measured.width,
      originHeight: measured.height,
    };
    setSize({ width: measured.width, height: measured.height });
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  const onResizePointerMove = (event: ReactPointerEvent<HTMLSpanElement>) => {
    const session = resizeSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;

    const minWidth = Math.min(MIN_WIDTH, Math.max(0, window.innerWidth - VIEWPORT_MARGIN));
    const minHeight = Math.min(MIN_HEIGHT, Math.max(0, window.innerHeight - VIEWPORT_MARGIN));
    const maxWidth = Math.max(minWidth, window.innerWidth - VIEWPORT_MARGIN);
    const maxHeight = Math.max(minHeight, window.innerHeight - VIEWPORT_MARGIN);
    const nextWidth = clamp(
      session.originWidth + event.clientX - session.startX,
      minWidth,
      maxWidth,
    );
    const nextHeight = clamp(
      session.originHeight + event.clientY - session.startY,
      minHeight,
      maxHeight,
    );
    const nextSize: MeasuredDialogSize = { width: nextWidth, height: nextHeight };
    measuredSizeRef.current = nextSize;
    setSize(nextSize);
    setPosition((prev) => (prev ? clampDialogPosition(prev.x, prev.y, nextSize) : prev));
  };

  const endResizeSession = (event: ReactPointerEvent<HTMLSpanElement>) => {
    const session = resizeSessionRef.current;
    if (!session || session.pointerId !== event.pointerId) return;
    resizeSessionRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const effectiveWidth = size?.width ?? width;
  const effectiveHeight = size?.height ?? height;

  const positionStyle: CSSProperties | undefined = position
    ? {
        position: 'fixed',
        left: position.x,
        top: position.y,
        margin: 0,
        transform: 'none',
      }
    : undefined;

  const heightStyle: CSSProperties | undefined =
    effectiveHeight === undefined ? undefined : { height: effectiveHeight };

  const renderTitle: ReactNode =
    draggable && title !== null && title !== undefined ? (
      <div
        className="wh-dialog-drag-handle"
        onPointerDown={onDragPointerDown}
        onPointerMove={onDragPointerMove}
        onPointerUp={endDragSession}
        onPointerCancel={endDragSession}
        onLostPointerCapture={endDragSession}
      >
        {title}
      </div>
    ) : title;

  const shouldWrapModal = Boolean(modalRender || resizable || effectiveHeight !== undefined);
  const renderModal = (node: ReactNode): ReactNode => (
    <>
      {modalRender ? modalRender(node) : node}
      {resizable ? (
        <span
          className="wh-dialog-resize-handle"
          onPointerDown={onResizePointerDown}
          onPointerMove={onResizePointerMove}
          onPointerUp={endResizeSession}
          onPointerCancel={endResizeSession}
          onLostPointerCapture={endResizeSession}
        />
      ) : null}
    </>
  );

  const dialogClassName = [
    'wh-dialog',
    effectiveHeight === undefined ? '' : 'wh-dialog--fixed-size',
    className,
  ]
    .filter(Boolean)
    .join(' ');

  return (
    <Modal
      {...props}
      title={renderTitle}
      centered={position === null ? centered : false}
      className={dialogClassName}
      style={{ ...style, ...positionStyle, ...heightStyle }}
      width={effectiveWidth}
      modalRender={shouldWrapModal ? renderModal : undefined}
      afterOpenChange={(nextOpen) => {
        if (!nextOpen) resetInteraction();
        afterOpenChange?.(nextOpen);
      }}
    >
      {children}
    </Modal>
  );
}
