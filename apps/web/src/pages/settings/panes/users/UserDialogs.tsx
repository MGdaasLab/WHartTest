import React from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme, type Language } from '../../../../host/ThemeProvider';
import { Button } from 'antd';


const DIALOG_COPY: Record<Language, { cancel: string; processing: string }> = {
  zh: {
    cancel: '取消',
    processing: '处理中…',
  },
  en: {
    cancel: 'Cancel',
    processing: 'Processing…',
  },
};

export interface UserDialogProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: React.ReactNode;
  footer?: React.ReactNode;
  size?: 'sm' | 'md' | 'lg';
  busy?: boolean;
}

/** 用户与成员页专用弹窗骨架（委托 AppDialog）。 */
export function UserDialog({ open, title, onClose, children, footer, size = 'md', busy = false }: UserDialogProps) {
  return (
    <AppDialog open={open} title={title} busy={busy} onClose={onClose} size={size} footer={footer}>
      {children}
    </AppDialog>
  );
}

export interface UserConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  confirmLabel: string;
  /** 破坏性操作（停用/删除账号）用 danger 按钮。 */
  tone?: 'danger' | 'primary';
  busy?: boolean;
  error?: string | null;
  onConfirm: () => void;
  onClose: () => void;
}

/** 写操作前的二次确认，提交中禁用关闭，失败信息就地展示。 */
export function UserConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  tone = 'primary',
  busy = false,
  error,
  onConfirm,
  onClose,
}: UserConfirmDialogProps) {
  const { language } = useTheme();
  const copy = DIALOG_COPY[language];

  return (
    <UserDialog
      open={open}
      title={title}
      size="sm"
      busy={busy}
      onClose={busy ? () => undefined : onClose}
      footer={
        <>
          <Button
            className="btn"
            htmlType="button"
            onClick={onClose}
            disabled={busy}
            data-autofocus={tone === 'danger' ? '' : undefined}
          >
            {copy.cancel}
          </Button>
          <Button
            className={tone === 'danger' ? 'btn btn-danger' : 'btn btn-primary'}
            htmlType="button"
            onClick={onConfirm}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.processing : confirmLabel}
          </Button>
        </>
      }
    >
      <p className="ump-confirm-text">{description}</p>
      {error ? (
        <div className="callout callout--danger ump-dialog-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </UserDialog>
  );
}
