import React, { useEffect, useState } from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme } from '../../../../host/ThemeProvider';
import { SKILLS_COPY } from './Skills.copy';
import { Button } from 'antd';


export interface SkillsConfirmDialogProps {
  open: boolean;
  title: string;
  description: string;
  detail?: React.ReactNode;
  confirmLabel: string;
  tone?: 'default' | 'danger';
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}

export function SkillsConfirmDialog({
  open,
  title,
  description,
  detail,
  confirmLabel,
  tone = 'default',
  onCancel,
  onConfirm,
}: SkillsConfirmDialogProps) {
  const { language } = useTheme();
  const copy = SKILLS_COPY[language].confirm;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) {
      setBusy(false);
      setError(null);
    }
  }, [open]);

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await onConfirm();
    } catch (err) {
      setError(err instanceof Error ? err.message : copy.fallbackError);
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={open}
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={title}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onCancel} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          <Button
            className={tone === 'danger' ? 'btn btn-danger' : 'btn btn-primary'}
            htmlType="button"
            onClick={() => void confirm()}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.processing : confirmLabel}
          </Button>
        </>
      }
    >
      <p className="skl-confirm-text">{description}</p>
      {detail ? <div className="skl-confirm-detail">{detail}</div> : null}
      {error ? (
        <div className="callout callout--danger skl-confirm-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </AppDialog>
  );
}
