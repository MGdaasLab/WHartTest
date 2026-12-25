import { Checkbox } from 'antd';
import { useEffect, useId, useState } from 'react';
import { useTheme } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { ModelConfigRefreshIcon } from './ModelConfigIcons';
import { PROVIDER_COPY } from './ProviderCopy';
import type { AiProviderRecord, ProviderRemoteModel } from './ProviderApi';

export interface ProviderAddModelsDialogProps {
  open: boolean;
  provider: AiProviderRecord | null;
  busy: boolean;
  error: string | null;
  onFetchModels: (provider: AiProviderRecord) => Promise<ProviderRemoteModel[]>;
  onSubmit: (provider: AiProviderRecord, modelIds: string[]) => void;
  onClose: () => void;
}

/** 添加模型：从该服务商的远端列表多选，或手动填模型 ID（回车加入），一次批量创建。 */
export function ProviderAddModelsDialog(props: ProviderAddModelsDialogProps) {
  const { open, provider, busy, error, onFetchModels, onSubmit, onClose } = props;
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const uid = useId().replace(/:/g, '');
  const manualId = 'pvdr-add-manual-' + uid;

  const [remote, setRemote] = useState<ProviderRemoteModel[] | null>(null);
  const [fetching, setFetching] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [manual, setManual] = useState('');

  useEffect(() => {
    if (!open) return;
    setRemote(null);
    setFetchError(null);
    setSelected([]);
    setManual('');
  }, [open, provider]);

  const addManual = () => {
    const value = manual.trim();
    if (!value) return;
    setSelected((prev) => (prev.includes(value) ? prev : [...prev, value]));
    setManual('');
  };

  const loadRemote = async () => {
    if (!provider) return;
    setFetching(true);
    setFetchError(null);
    try {
      setRemote(await onFetchModels(provider));
    } catch (err) {
      setFetchError(err instanceof Error && err.message ? err.message : copy.remoteEmpty);
    } finally {
      setFetching(false);
    }
  };

  const toggle = (modelId: string) => {
    setSelected((prev) =>
      prev.includes(modelId) ? prev.filter((item) => item !== modelId) : [...prev, modelId],
    );
  };

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      size="md"
      busy={busy || fetching}
      title={copy.addModelsTitle(provider ? provider.name : '')}
      footer={
        <div className="mcfg-editor-footer">
          <span className="field-hint">{selected.length ? copy.selectedCount(selected.length) : copy.addModelsEmpty}</span>
          <div className="mcfg-editor-actions">
            <button type="button" className="btn" onClick={onClose} disabled={busy}>
              {copy.cancel}
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || selected.length === 0 || !provider}
              onClick={() => {
                if (provider) onSubmit(provider, selected);
              }}
            >
              {busy ? copy.saving : copy.addModelsAction}
            </button>
          </div>
        </div>
      }
    >
      <div className="mcfg-editor-form">
        {fetchError || error ? (
          <div className="callout callout--danger mcfg-dialog-error" role="alert">
            {error || fetchError}
          </div>
        ) : null}
        <p className="mcfg-confirm-text">{copy.addModelsHint}</p>
        <span className="field-hint">{copy.catalogDefaultsHint}</span>

        <div className="field">
          <label className="field-label" htmlFor={manualId}>
            {copy.addModelsManual}
          </label>
          <div className="mcfg-addon-row">
            <input
              className="input mono-sm"
              id={manualId}
              type="text"
              data-autofocus=""
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={manual}
              placeholder={copy.addModelsManualPlaceholder}
              onChange={(event) => setManual(event.target.value)}
              onKeyDown={(event) => {
                if (event.key !== 'Enter') return;
                event.preventDefault();
                addManual();
              }}
            />
            <button type="button" className="btn mcfg-addon-btn" onClick={addManual} disabled={!manual.trim()}>
              {copy.addModelsManualAdd}
            </button>
            <button
              type="button"
              className="btn mcfg-addon-btn"
              onClick={() => void loadRemote()}
              disabled={fetching || !provider}
            >
              <ModelConfigRefreshIcon />
              {fetching ? copy.fetchingModels : copy.fetchModels}
            </button>
          </div>
        </div>

        {selected.length ? (
          <div className="mcfg-chip-row">
            {selected.map((modelId) => (
              <button
                key={modelId}
                type="button"
                className="mcfg-chip"
                title={copy.removeHeader}
                onClick={() => toggle(modelId)}
              >
                <span className="mono-sm">{modelId}</span>
                <span aria-hidden="true">×</span>
              </button>
            ))}
          </div>
        ) : null}

        {remote && remote.length === 0 ? <span className="field-hint">{copy.remoteEmpty}</span> : null}
        {remote && remote.length ? (
          <>
            <span className="field-hint">{copy.remoteHint(remote.length)}</span>
            <div className="mcfg-remote-grid">
              {remote.map((item) => {
                const checked = selected.includes(item.modelId);
                return (
                  <Checkbox

                    key={item.modelId}

                    className={checked ? 'mcfg-remote-item is-on' : 'mcfg-remote-item'}

                    checked={checked}

                    onChange={() => toggle(item.modelId)}

                  >

                    <p className="mcfg-remote-name">{item.name || item.modelId}</p>
                </Checkbox>
                );
              })}
            </div>
          </>
        ) : null}
      </div>
    </AppDialog>
  );
}
