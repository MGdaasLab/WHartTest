/** 快捷对话设置的写操作二次确认：保存与恢复默认。 */
import { useEffect, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { describeQuickChatError } from './QuickChat.api';
import { Button } from 'antd';


const DIALOG_COPY: Record<Language, { close: string; cancel: string; busy: string }> = {
  zh: { close: '关闭', cancel: '取消', busy: '处理中…' },
  en: { close: 'Close', cancel: 'Cancel', busy: 'Processing…' },
};

export interface QuickChatConfirmSpec {
  title: string;
  description: string;
  detail?: string[];
  confirmLabel: string;
  /** 破坏性操作（恢复默认）用 danger 样式。 */
  danger?: boolean;
  onConfirm: () => Promise<void>;
}

export interface QuickChatLeaveSpec {
  title: string;
  description: string;
  leaveLabel: string;
  saveLabel: string;
  onLeave: () => Promise<void>;
  onSave: () => Promise<void>;
}

export function QuickChatConfirmDialog({
  spec,
  onCancel,
}: {
  spec: QuickChatConfirmSpec | null;
  onCancel: () => void;
}) {
  const { language } = useTheme();
  const copy = DIALOG_COPY[language] ?? DIALOG_COPY.zh;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!spec) return;
    setBusy(false);
    setError(null);
  }, [spec]);

  if (!spec) return null;

  const confirm = async () => {
    setBusy(true);
    setError(null);
    try {
      await spec.onConfirm();
    } catch (err) {
      setError(describeQuickChatError(err, language));
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={spec.title}
      footer={
        <>
          <Button htmlType="button" className="btn" onClick={onCancel} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          {spec.danger ? (
            <Button
              htmlType="button"
              className="btn btn-danger"
              onClick={() => void confirm()}
              disabled={busy}
              type="primary"
              danger>
              {busy ? copy.busy : spec.confirmLabel}
            </Button>
          ) : (
            <Button
              htmlType="button"
              className="btn btn-primary"
              data-onboarding="quickchat-save-confirm"
              onClick={() => void confirm()}
              disabled={busy}
              type="primary"
              danger>
              {busy ? copy.busy : spec.confirmLabel}
            </Button>
          )}
        </>
      }
    >
      <p className="qc-confirm-text">{spec.description}</p>
      {spec.detail && spec.detail.length > 0 ? (
        <ul className="qc-confirm-detail">
          {spec.detail.map((line) => (
            <li key={line}>{line}</li>
          ))}
        </ul>
      ) : null}
      {error ? (
        <div className="callout callout--danger qc-confirm-error" role="alert">
          {error}
        </div>
      ) : null}
    </AppDialog>
  );
}

/** 未保存离开确认：左侧离开（丢弃草稿），右侧保存后离开。 */
export function QuickChatLeaveDialog({
  spec,
  onCancel,
}: {
  spec: QuickChatLeaveSpec | null;
  onCancel: () => void;
}) {
  const { language } = useTheme();
  const copy = DIALOG_COPY[language] ?? DIALOG_COPY.zh;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!spec) return;
    setBusy(false);
    setError(null);
  }, [spec]);

  if (!spec) return null;

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(describeQuickChatError(err, language));
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open
      onClose={onCancel}
      busy={busy}
      size="sm"
      title={spec.title}
      footer={
        <>
          <Button
            htmlType="button"
            className="btn btn-danger"
            onClick={() => void run(spec.onLeave)}
            disabled={busy}
            type="primary"
            danger
          >
            {spec.leaveLabel}
          </Button>
          <Button
            htmlType="button"
            className="btn btn-primary"
            onClick={() => void run(spec.onSave)}
            disabled={busy}
            type="primary"
            data-autofocus
          >
            {busy ? copy.busy : spec.saveLabel}
          </Button>
        </>
      }
    >
      <p className="qc-confirm-text">{spec.description}</p>
      {error ? (
        <div className="callout callout--danger qc-confirm-error" role="alert">
          {error}
        </div>
      ) : null}
    </AppDialog>
  );
}
