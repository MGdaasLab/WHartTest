/**
 * 「从其他版本复制」(contract §5 `library/clone-from-version`, §9.10): copies APIs, API cases
 * and scenarios from a previous version into the current one. Sources are every version of the
 * host context except the current one (archived ones labeled); environments are project-level
 * and have no such entry. Ported from the vanilla `ui/app.js` clone dialog.
 */
import React, { useMemo, useState } from 'react';
import { App as AntdApp, Button, Select } from 'antd';
import { AppDialog } from '../../../components/AppDialog';
import { useHost } from '../../../hooks/useHost';
import { getCopy } from '../../../i18n';
import { resolveError } from '../../../api';
import { num } from '../../../utils/format';
import { runClone } from '../ApiTestingPage';

interface Props {
  open: boolean;
  onClose: () => void;
  onDone: () => void;
}

export function CloneDialog({ open, onClose, onDone }: Props) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();
  const [fromVersionId, setFromVersionId] = useState('');
  const [busy, setBusy] = useState(false);

  const others = useMemo(() => {
    void open;
    return (host.versions || [])
      .filter((v) => v && v.id && v.id !== host.versionId)
      .map((v) => ({
        value: v.id,
        label: v.status === 'archived' ? t.archivedVersion(v.name || v.id) : v.name || v.id,
      }));
  }, [open, host.versions, host.versionId, t]);

  if (!open) return null;
  const source = (host.versions || []).find((v) => v.id === fromVersionId);

  const confirm = async () => {
    if (!fromVersionId) return;
    setBusy(true);
    try {
      const res = await runClone(fromVersionId, source ? source.name || undefined : undefined);
      message.success(t.cloneOk(num(res.apis), num(res.tests), num(res.scenarios), num(res.models)));
      onDone();
    } catch (err) {
      // `version_not_empty` (the current version already has data) reports as usual.
      message.error(resolveError(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <AppDialog
      title={t.cloneTitle}
      open={open}
      onClose={onClose}
      size="sm"
      footer={
        <>
          <Button onClick={onClose} disabled={busy}>{t.cancel}</Button>
          <Button
            type="primary"
            loading={busy}
            disabled={others.length === 0}
            onClick={() => void confirm()}
          >
            {t.confirm}
          </Button>
        </>
      }
    >
      {others.length > 0 ? (
        <Select
          className="at-select"
          style={{ width: '100%' }}
          value={fromVersionId || others[0]?.value}
          onChange={(value) => setFromVersionId(String(value))}
          options={others}
          aria-label={t.cloneTitle}
        />
      ) : (
        <p className="at-dialog-hint">{t.cloneNoSource}</p>
      )}
    </AppDialog>
  );
}
