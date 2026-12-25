/**
 * 全站共用的轻量提示 Hook。
 * 实际渲染由 AntdProvider 内的 AntdApp Message 承担；这里保留既有调用面并负责 tone / duration 映射。
 */
import { useCallback } from 'react';
import { App as AntdApp } from 'antd';

export type ToastTone = 'success' | 'error' | 'danger' | 'warning' | 'info';

export interface ToastItem {
  id: number;
  message: string;
  tone: ToastTone;
}

const DEFAULT_TOAST_TTL_MS = 4200;
const EMPTY_TOASTS: readonly ToastItem[] = [];

let toastSequence = 0;

export function useToasts(ttlMs = DEFAULT_TOAST_TTL_MS) {
  const { message } = AntdApp.useApp();

  const dismiss = useCallback(
    (id: number) => {
      message.destroy(id);
    },
    [message],
  );

  const push = useCallback(
    (content: string, tone: ToastTone = 'success'): void => {
      toastSequence += 1;
      const id = toastSequence;
      message.open({
        key: id,
        content,
        duration: ttlMs / 1000,
        type: tone === 'danger' ? 'error' : tone,
      });
    },
    [message, ttlMs],
  );

  return {
    items: EMPTY_TOASTS,
    toasts: EMPTY_TOASTS,
    push,
    toast: push,
    dismiss,
  };
}

/** 兼容既有页面挂载点；Message 的上下文由 AntdProvider 统一渲染。 */
export function ToastHost(_props: {
  items?: readonly ToastItem[];
  onDismiss?: (id: number) => void;
}) {
  return null;
}
