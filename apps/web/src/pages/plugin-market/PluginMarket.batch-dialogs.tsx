/** 插件市场的批量/危险操作弹窗：卸载、批量启停。 */
import { useState } from 'react';
import { useTheme } from '../../host/ThemeProvider';
import { marketCopy } from './PluginMarket.i18n';
import { InteropConsumersWarning } from './PluginMarket.interop';
import { DialogError, ModalShell } from './PluginMarket.states';
import {
  resolvePluginStatus,
  statusColor,
  statusTone,
  type BatchAction,
  type MarketPlugin,
  type PluginInteropConsumer,
  type Retention,
} from './PluginMarket.types';
import { Agreement, Note, useDialogSubmit } from './PluginMarket.ui';
import { Button, Radio, Tag } from 'antd';


function RetentionPicker({
  value,
  name,
  onChange,
  disabled,
}: {
  value: Retention;
  name: string;
  onChange: (next: Retention) => void;
  disabled?: boolean;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const options: Retention[] = ['keep', 'export', 'purge'];
  return (
    <div className="pmk-radio-list">
      {options.map((option) => (
        <label className={`pmk-radio${option === 'purge' ? ' is-danger' : ''}`} key={option}>
          <Radio
            name={name}
            value={option}
            checked={value === option}
            disabled={disabled}
            onChange={() => onChange(option)}
          />
          <span className="pmk-radio-copy">
            <b>{t.dialogs.retentionTitles[option]}</b>
            <span>{t.dialogs.retentionDescriptions[option]}</span>
          </span>
        </label>
      ))}
    </div>
  );
}

export function UninstallDialog({
  item,
  onClose,
  onConfirm,
}: {
  item: MarketPlugin;
  onClose: () => void;
  onConfirm: (retention: Retention) => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [agree, setAgree] = useState(false);
  const [retention, setRetention] = useState<Retention>('keep');
  const { busy, error, submit } = useDialogSubmit(() => onConfirm(retention), onClose);
  return (
    <ModalShell
      title={t.dialogs.uninstallTitle(item.name)}
      subtitle={item.pluginId}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button className="btn btn-danger" htmlType="button" onClick={() => void submit()} disabled={!agree || busy} danger>
            {busy ? t.dialogs.uninstalling : t.dialogs.uninstallSubmit}
          </Button>
        </>
      }
    >
      <Note tone="danger">{t.dialogs.uninstallWarn(item.tags.length)}</Note>
      <InteropConsumersWarning consumers={item.interopConsumers ?? []} />
      <div className="field-label pmk-field-gap">{t.dialogs.retentionLabel}</div>
      <RetentionPicker value={retention} name="pmk-retention" onChange={setRetention} disabled={busy} />
      <Agreement checked={agree} onChange={setAgree} disabled={busy}>
        {t.dialogs.uninstallAgree}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}

export function BatchDialog({
  action,
  items,
  onClose,
  onConfirm,
}: {
  action: BatchAction;
  items: MarketPlugin[];
  onClose: () => void;
  onConfirm: (retention: Retention) => Promise<void>;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [agree, setAgree] = useState(false);
  const [retention, setRetention] = useState<Retention>('keep');
  const { busy, error, submit } = useDialogSubmit(() => onConfirm(retention), onClose);
  const actionLabel = t.dialogs.batchLabels[action];
  const danger = action === 'disable' || action === 'uninstall';
  const affectedConsumers: PluginInteropConsumer[] = [];
  if (danger) {
    const targetIds = new Set(items.map((it) => it.pluginId));
    const merged = new Map<string, PluginInteropConsumer>();
    for (const it of items) {
      for (const c of it.interopConsumers ?? []) {
        if (targetIds.has(c.pluginId)) continue;
        const prev = merged.get(c.pluginId);
        if (!prev) {
          merged.set(c.pluginId, { ...c, exports: [...c.exports] });
        } else {
          prev.optional = prev.optional && c.optional;
          prev.exports = Array.from(new Set([...prev.exports, ...c.exports]));
        }
      }
    }
    affectedConsumers.push(...merged.values());
  }

  return (
    <ModalShell
      title={actionLabel}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
            {t.cancel}
          </Button>
          <Button
            className={`btn ${danger ? 'btn-danger' : 'btn-primary'}`}
            htmlType="button"
            onClick={() => void submit()}
            disabled={!agree || busy}
           type="primary" danger>
            {busy ? t.dialogs.batchProcessing : actionLabel}
          </Button>
        </>
      }
    >
      <div className="pmk-batch-list">
        {items.map((item) => (
          <div className="pmk-batch-item" key={item.marketId}>
            <span className="pmk-batch-name">{item.name}</span>
            <Tag color="default" className="tag tag--outline">{item.version}</Tag>
            <Tag color={statusColor(resolvePluginStatus(item))} className={`tag tag--${statusTone(resolvePluginStatus(item))}`}>
              {t.statusNames[resolvePluginStatus(item)] || item.statusLabel}
            </Tag>
          </div>
        ))}
      </div>
      {danger ? <InteropConsumersWarning consumers={affectedConsumers} /> : null}
      {action === 'uninstall' ? (
        <>
          <div className="field-label pmk-field-gap">{t.dialogs.retentionLabel}</div>
          <RetentionPicker value={retention} name="pmk-batch-retention" onChange={setRetention} disabled={busy} />
          <Note tone="danger">{t.dialogs.batchUninstallWarn}</Note>
        </>
      ) : null}
      <Agreement checked={agree} onChange={setAgree} disabled={busy}>
        {t.dialogs.batchAgree(actionLabel, items.length)}
      </Agreement>
      <DialogError message={error} />
    </ModalShell>
  );
}

