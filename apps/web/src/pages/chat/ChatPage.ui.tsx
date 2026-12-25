/**
 * LLM 对话页的通用反馈件：二次确认与错误提示。
 * 样式复用 theme.css 的 modal / callout。
 */
import { useState } from 'react';
import { AppDialog } from '../../host/AppDialog';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { describeError } from './ChatPage.api';
import { Button } from 'antd';

/** 确认框固定按钮文案双语（WHTEST-2580）。 */
const CONFIRM_BUTTON_COPY: Record<Language, { cancel: string; busy: string }> = {
  zh: { cancel: '取消', busy: '处理中…' },
  en: { cancel: 'Cancel', busy: 'Working…' },
};

export interface ConfirmSpec {
  title: string;
  description: string;
  confirmLabel: string;
  danger?: boolean;
  run: () => Promise<void>;
}

export function ConfirmDialog({ spec, onClose }: { spec: ConfirmSpec; onClose: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const copy = CONFIRM_BUTTON_COPY[useTheme().language];

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await spec.run();
      onClose();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      className="chat-dialog-blur-off"
      open
      onClose={onClose}
      busy={busy}
      size="sm"
      title={spec.title}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy} data-autofocus>
            {copy.cancel}
          </Button>
          <Button
            className={`btn ${spec.danger ? 'btn-danger' : 'btn-primary'}`}
            htmlType="button"
            onClick={() => void submit()}
            disabled={busy}
           type="primary" danger>
            {busy ? copy.busy : spec.confirmLabel}
          </Button>
        </>
      }
    >
      <p className="chat-confirm-text">{spec.description}</p>
      {error ? <div className="callout callout--danger chat-confirm-error">{error}</div> : null}
    </AppDialog>
  );
}

export function ChatCallout({
  tone = 'danger',
  title,
  detail,
  actionLabel,
  onAction,
}: {
  tone?: 'danger' | 'warning';
  title: string;
  detail?: string;
  actionLabel?: string;
  onAction?: () => void;
}) {
  return (
    <div className={`callout ${tone === 'warning' ? 'callout--warning' : 'callout--danger'} chat-callout`}>
      <div>
        <b>{title}</b>
        {detail ? <div className="chat-callout-detail">{detail}</div> : null}
      </div>
      {actionLabel && onAction ? (
        <Button className="btn btn-sm" htmlType="button" onClick={onAction} size="small">
          {actionLabel}
        </Button>
      ) : null}
    </div>
  );
}
