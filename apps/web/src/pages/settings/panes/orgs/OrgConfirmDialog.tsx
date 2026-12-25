import React from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { Button } from 'antd';


const ORG_CONFIRM_COPY: Record<
  Language,
  { confirm: string; cancel: string; close: string; processing: string }
> = {
  zh: { confirm: '确认', cancel: '取消', close: '关闭', processing: '处理中…' },
  en: { confirm: 'Confirm', cancel: 'Cancel', close: 'Close', processing: 'Processing…' },
};

export interface OrgConfirmDialogProps {
  title: string;
  description?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** danger 用于停用/删除等破坏性动作。 */
  tone?: 'primary' | 'danger';
  busy?: boolean;
  error?: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}

/** 组织写操作二次确认弹窗：Esc / 点遮罩可取消，提交中禁用关闭，失败信息就地展示。 */
export function OrgConfirmDialog({
  title,
  description,
  confirmLabel,
  cancelLabel,
  tone = 'primary',
  busy = false,
  error = null,
  onConfirm,
  onCancel,
}: OrgConfirmDialogProps) {
  const { language } = useTheme();
  const copy = ORG_CONFIRM_COPY[language];

  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={title}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onCancel} disabled={busy} data-autofocus>
            {cancelLabel ?? copy.cancel}
          </Button>
          <Button
            className={`btn ${tone === 'danger' ? 'btn-danger' : 'btn-primary'}`}
            htmlType="button"
            onClick={onConfirm}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.processing : (confirmLabel ?? copy.confirm)}
          </Button>
        </>
      }
    >
      {description ? <div className="org-confirm-body">{description}</div> : null}
      {error ? (
        <p className="org-confirm-error" role="alert">
          {error}
        </p>
      ) : null}
    </AppDialog>
  );
}
