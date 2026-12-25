import { useEffect, useState } from 'react';
import { App as AntdApp, Button, Select } from 'antd';
import { errorMessage, write } from '../api';
import { AppDialog } from '../components';
import { useUiApp } from './context';
import type { CloneVersionDialogProps } from './contracts';

interface CloneResult {
  clonedCases: number;
  clonedSuites: number;
}

/** Shown when the current version is empty: clone cases / suites from another version. */
export function CloneVersionDialog({ open, onClose }: CloneVersionDialogProps) {
  const { host, afterWrite, bumpDataVersion } = useUiApp();
  const copy = host.t;
  const { message } = AntdApp.useApp();
  const [fromId, setFromId] = useState('');
  const [busy, setBusy] = useState(false);

  const others = (host.versions || []).filter((v) => v && v.id && v.id !== host.versionId);
  const options = others.map((v) => ({ value: v.id, label: v.name || v.id }));

  useEffect(() => {
    if (!open) return;
    setFromId((current) => (others.some((v) => v.id === current) ? current : others[0]?.id || ''));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, host.versionId, host.versions]);

  const onConfirm = async () => {
    if (!fromId) return;
    const fromVer = others.find((v) => v.id === fromId);
    setBusy(true);
    try {
      const res = await write<CloneResult>('library/clone-from-version', {
        fromVersionId: fromId,
        fromVersionName: fromVer ? fromVer.name : fromId,
      });
      message.success(copy.cloneDone(String(res.clonedCases), String(res.clonedSuites)));
      onClose();
      await afterWrite('all');
      bumpDataVersion();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      open={open && others.length > 0}
      onClose={onClose}
      title={copy.cloneTitle}
      size="sm"
      busy={busy}
      footer={(
        <>
          <Button onClick={onClose} disabled={busy}>{copy.cancel}</Button>
          <Button type="primary" onClick={() => void onConfirm()} loading={busy} disabled={!fromId}>
            {copy.cloneConfirm}
          </Button>
        </>
      )}
    >
      <div className="ua-clone-body">
        <p className="ua-hint-text">{copy.cloneHint}</p>
        <label className="ua-field">
          <span className="ua-field-label">{copy.cloneSourceLabel}</span>
          <Select
            value={fromId || undefined}
            options={options}
            onChange={(value) => setFromId(String(value || ''))}
            disabled={busy}
            aria-label={copy.cloneSourceLabel}
          />
        </label>
      </div>
    </AppDialog>
  );
}
