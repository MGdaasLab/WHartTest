import { useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { describeRoleError } from './roleApi';
import { Button } from 'antd';


const CONFIRM_COPY: Record<
  Language,
  { deleteLabel: string; close: string; cancel: string; processing: string }
> = {
  zh: { deleteLabel: '删除', close: '关闭', cancel: '取消', processing: '处理中…' },
  en: { deleteLabel: 'Delete', close: 'Close', cancel: 'Cancel', processing: 'Processing…' },
};

interface ConfirmDialogProps {
  title: string;
  description: string;
  confirmLabel?: string;
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}

/** 破坏性操作的二次确认；失败时保留弹窗并给出可读原因。 */
export function ConfirmDialog({
  title,
  description,
  confirmLabel,
  onCancel,
  onConfirm,
}: ConfirmDialogProps) {
  const { language } = useTheme();
  const copy = CONFIRM_COPY[language];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await onConfirm();
    } catch (err) {
      setError(describeRoleError(err, language));
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={title}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onCancel} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          <Button htmlType="button" className="btn btn-danger" onClick={() => void confirm()} disabled={busy} danger>
            {busy ? copy.processing : (confirmLabel ?? copy.deleteLabel)}
          </Button>
        </>
      }
    >
      <p className="role-confirm-text">{description}</p>
      {error ? (
        <div className="role-form-error" role="alert">
          {error}
        </div>
      ) : null}
    </AppDialog>
  );
}
