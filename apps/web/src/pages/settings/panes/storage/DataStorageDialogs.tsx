/**
 * 存储与数据页的通用状态件：骨架、错误态、空态、提示条与二次确认弹窗。
 * 视觉沿用 theme.css 的 panel / empty / skeleton / callout / modal token。
 */
import { useState } from 'react';
import { AppDialog } from '../../../../host/AppDialog';
import { useTheme } from '../../../../host/ThemeProvider';
import { Card, Button, Checkbox } from 'antd';
import { EmptyData } from '../../../../components/empty';
import { dataStorageCopy } from './DataStorage.copy';


export type NoticeTone = 'success' | 'error' | 'info';

export interface NoticeState {
  tone: NoticeTone;
  text: string;
}

export interface ChangeItem {
  label: string;
  from: string;
  to: string;
}

export function DataStorageSkeleton() {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  return (
    <div className="ds-body" aria-busy="true" aria-label={copy.loadingAria}>
      {[0, 1].map((card) => (
        <Card className="panel ds-card" key={card}>
          <div className="panel-header">
            <span className="skeleton" style={{ display: 'block', width: 132, height: 14 }} />
          </div>
          <div className="panel-body ds-skeleton-body">
            {Array.from({ length: 4 }).map((_, row) => (
              <span
                key={row}
                className="skeleton"
                style={{ display: 'block', height: 12, width: row % 2 ? '46%' : '68%' }}
              />
            ))}
          </div>
        </Card>
      ))}
    </div>
  );
}

export function DataStorageErrorState({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  return (
    <div className="panel">
      <div className="empty">
        <div className="empty-title">{copy.loadFailedTitle}</div>
        <div className="empty-desc">{message}</div>
        <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
          {copy.retry}
        </Button>
      </div>
    </div>
  );
}

export function DataStorageInlineError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  return (
    <div className="callout callout--danger ds-inline-alert" role="alert">
      <span>{message}</span>
      <Button htmlType="button" className="btn btn-sm" onClick={onRetry} size="small">
        {copy.retry}
      </Button>
    </div>
  );
}

export function DataStorageEmptyBlock({ title, desc }: { title: string; desc: string }) {
  return (
    <EmptyData variant="plain" title={title} description={desc} />
  );
}

export interface DataStorageConfirmProps {
  title: string;
  description: string;
  impacts: string[];
  confirmLabel: string;
  /** 危险操作：确认按钮用 btn-danger。 */
  danger?: boolean;
  /** 需要勾选「我已了解影响」才能确认。 */
  requireAck?: boolean;
  busy: boolean;
  error: string | null;
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}

/** 写操作 / 危险操作的二次确认；失败时保留弹窗并给出可读原因。 */
export function DataStorageConfirm({
  title,
  description,
  impacts,
  confirmLabel,
  danger = false,
  requireAck = false,
  busy,
  error,
  onCancel,
  onConfirm,
}: DataStorageConfirmProps) {
  const { language } = useTheme();
  const copy = dataStorageCopy(language);
  const [ack, setAck] = useState(!requireAck);
  const [localError, setLocalError] = useState<string | null>(null);

  const run = async () => {
    if (!ack || busy) return;
    setLocalError(null);
    try {
      await onConfirm();
    } catch (err) {
      setLocalError(err instanceof Error && err.message ? err.message : copy.operationFailed);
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
          <Button
            htmlType="button"
            className={`btn ${danger ? 'btn-danger' : 'btn-primary'}`}
            onClick={() => void run()}
            disabled={busy || !ack}
           type="primary" danger>
            {busy ? copy.processing : confirmLabel}
          </Button>
        </>
      }
    >
      <div className="ds-confirm-body">
        <p className="dialog-text">{description}</p>
        {impacts.length ? (
          <ul className="ds-confirm-list">
            {impacts.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        ) : null}
        {requireAck ? (
          <label className="ds-confirm-ack">
            <Checkbox  checked={ack} onChange={(ev) => setAck(ev.target.checked)} disabled={busy} />
            <span>{copy.ackLabel}</span>
          </label>
        ) : null}
        {localError || error ? (
          <div className="ds-form-error" role="alert">
            {localError || error}
          </div>
        ) : null}
      </div>
    </AppDialog>
  );
}
