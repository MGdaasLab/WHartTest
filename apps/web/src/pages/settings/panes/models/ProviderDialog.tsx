import { useEffect, useId, useState } from 'react';
import { Button, Checkbox, Input, Select } from 'antd';
import { useTheme } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import { ONBOARDING_SELECT_EVENT } from '../../../../host/onboarding/onboarding';
import type {
  OnboardingSelectDetail,
  OnboardingSelectField,
} from '../../../../host/onboarding/onboarding';
import { ModelConfigEyeIcon, ModelConfigPlusIcon, ModelConfigRefreshIcon, ModelConfigTrashIcon } from './ModelConfigIcons';
import { createHeaderEntry, type CustomHeaderEntry } from './ModelConfigApi';
import {
  PROVIDER_COPY,
  PROVIDER_PRESETS,
  PROVIDER_PROTOCOLS,
  providerKeyLabel,
  type ProviderProtocol,
} from './ProviderCopy';
import {
  emptyProviderDraft,
  providerDraftFromRecord,
  validateProviderDraft,
  type AiProviderRecord,
  type ProviderDraft,
  type ProviderRemoteModel,
} from './ProviderApi';
import { deriveProviderKeyFromName } from './ProviderPool';

export interface ProviderDialogProps {
  open: boolean;
  mode: 'create' | 'edit';
  initial: AiProviderRecord | null;
  saving: boolean;
  error: string | null;
  /** 拉取该服务商的远端模型列表（新建时用草稿字段，编辑时用已存服务商）。 */
  onFetchModels: (draft: ProviderDraft) => Promise<ProviderRemoteModel[]>;
  /** 第三个参数是勾选中的远端模型（带展示名）；平台页不使用，项目侧建项目私有模型时取名字。 */
  onSubmit: (draft: ProviderDraft, selectedModelIds: string[], selectedModels?: ProviderRemoteModel[]) => void;
  onClose: () => void;
  /**
   * WHTEST-1264：新建时必须至少勾选一个远端模型才允许提交（项目私有模型没有「空供应商」形态，
   * 一个供应商草稿至少要落成一条项目模型）。平台模型配置页不传该开关，行为不变。
   */
  createRequiresModels?: boolean;
}

/** 通知新手指引弹窗内下拉框完成选择；仅派发自定义事件，不影响表单本身。 */
function notifyOnboardingSelect(field: OnboardingSelectField): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(
    new CustomEvent<OnboardingSelectDetail>(ONBOARDING_SELECT_EVENT, {
      detail: { field },
    }),
  );
}

/** 新建 / 编辑服务商：预设填入协议与地址，再补名称 / 密钥 / 请求头；新建时可顺手多选远端模型。 */
export function ProviderDialog(props: ProviderDialogProps) {
  const { open, mode, initial, saving, error, onFetchModels, onSubmit, onClose, createRequiresModels = false } = props;
  const { language } = useTheme();
  const copy = PROVIDER_COPY[language] ?? PROVIDER_COPY.zh;
  const uid = useId().replace(/:/g, '');
  const fieldId = (key: string) => 'pvdr-' + key + '-' + uid;

  const [draft, setDraft] = useState<ProviderDraft>(() =>
    initial ? providerDraftFromRecord(initial) : emptyProviderDraft(),
  );
  // 新建时标识默认跟随名称（仅「自定义」预设且用户未手动改过标识）；选预设 / 手动修改会关闭跟随。
  const [followName, setFollowName] = useState(mode === 'create');
  const [showKey, setShowKey] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [invalidField, setInvalidField] = useState<string | null>(null);
  const [remote, setRemote] = useState<ProviderRemoteModel[] | null>(null);
  const [remoteBusy, setRemoteBusy] = useState(false);
  const [remoteError, setRemoteError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [revealedHeaders, setRevealedHeaders] = useState<Record<string, boolean>>({});

  useEffect(() => {
    if (!open) return;
    setDraft(initial ? providerDraftFromRecord(initial) : emptyProviderDraft());
    setFollowName(mode === 'create');
    setShowKey(false);
    setLocalError(null);
    setInvalidField(null);
    setRemote(null);
    setRemoteError(null);
    setSelected([]);
    setRevealedHeaders({});
  }, [open, initial, mode]);

  const patch = (partial: Partial<ProviderDraft>) => {
    setDraft((prev) => ({ ...prev, ...partial }));
    if (localError) {
      setLocalError(null);
      setInvalidField(null);
    }
  };

  const applyPreset = (key: string) => {
    const preset = PROVIDER_PRESETS.find((item) => item.key === key);
    if (!preset) return;
    const isCustom = preset.key === 'custom';
    if (mode === 'create') setFollowName(isCustom);
    patch({
      // 内置预设保持稳定标识；「自定义」重置为跟随名称模式。
      providerKey: isCustom ? deriveProviderKeyFromName(draft.name) : preset.key,
      protocol: preset.protocol,
      baseUrl: draft.baseUrl.trim() ? draft.baseUrl : preset.baseUrl,
      name: draft.name.trim() ? draft.name : preset.key === 'custom' ? draft.name : preset.name + ' ' + '1',
    });
  };

  const changeProtocol = (protocol: ProviderProtocol) => {
    const preset = PROVIDER_PRESETS.find((item) => item.protocol === protocol);
    patch({ protocol, baseUrl: draft.baseUrl.trim() ? draft.baseUrl : preset ? preset.baseUrl : '' });
  };

  /** 选中预设：应用预设并通知新手指引；onChange 与 onSelect 共用，覆盖重选同值不触发 onChange 的场景。 */
  const selectPreset = (value: string) => {
    applyPreset(value);
    notifyOnboardingSelect('preset');
  };

  /** 选中协议：应用协议并通知新手指引；onChange 与 onSelect 共用，覆盖重选同值不触发 onChange 的场景。 */
  const selectProtocol = (value: string) => {
    changeProtocol(value as ProviderProtocol);
    notifyOnboardingSelect('protocol');
  };

  const updateHeader = (id: string, partial: Partial<CustomHeaderEntry>) => {
    patch({
      customHeaders: draft.customHeaders.map((entry) => (entry.id === id ? { ...entry, ...partial } : entry)),
    });
  };

  const removeHeader = (id: string) => {
    patch({ customHeaders: draft.customHeaders.filter((entry) => entry.id !== id) });
  };

  const loadRemote = async () => {
    setRemoteBusy(true);
    setRemoteError(null);
    try {
      const items = await onFetchModels(draft);
      setRemote(items);
    } catch (err) {
      setRemoteError(err instanceof Error && err.message ? err.message : copy.remoteEmpty);
    } finally {
      setRemoteBusy(false);
    }
  };

  const toggleSelected = (modelId: string) => {
    setSelected((prev) =>
      prev.includes(modelId) ? prev.filter((item) => item !== modelId) : [...prev, modelId],
    );
  };

  const submit = () => {
    const failure = validateProviderDraft(draft, copy);
    if (failure) {
      setLocalError(failure.message);
      setInvalidField(failure.fieldId);
      return;
    }
    setLocalError(null);
    setInvalidField(null);
    // 勾选中的远端模型对象一并交出（展示名在列）；平台页只用前两个参数，形状不变。
    const selectedModels = remote ? remote.filter((item) => selected.includes(item.modelId)) : [];
    onSubmit(draft, mode === 'create' ? selected : [], mode === 'create' ? selectedModels : []);
  };

  const remoteIds = remote ? remote.map((item) => item.modelId) : [];
  // createRequiresModels：一个模型都没勾就不允许创建（项目侧供应商必须至少落一条模型）。
  const needsModels = createRequiresModels && mode === 'create' && selected.length === 0;

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      size="lg"
      busy={saving || remoteBusy}
      title={mode === 'create' ? copy.createProviderTitle : copy.editProviderTitle}
      footer={
        <div className="mcfg-editor-footer">
          <span className="field-hint">
            {mode === 'create' && selected.length
              ? copy.selectedCount(selected.length)
              : needsModels
                ? copy.createNeedsModels
                : ''}
          </span>
          <div className="mcfg-editor-actions">
            <button type="button" className="btn" onClick={onClose} disabled={saving}>
              {copy.cancel}
            </button>
            <button type="button" className="btn btn-primary" data-onboarding="provider-submit" onClick={submit} disabled={saving || needsModels}>
              {saving ? copy.saving : mode === 'create' ? copy.createProviderAction : copy.saveProviderAction}
            </button>
          </div>
        </div>
      }
    >
      <form
        className="mcfg-editor-form mcfg-pvdr-form"
        data-onboarding="provider-dialog-content"
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          submit();
        }}
      >
        {localError || error ? (
          <div className="callout callout--danger mcfg-dialog-error" role="alert">
            {localError || error}
          </div>
        ) : null}

        <div className="form-grid mcfg-editor-grid">
          {mode === 'create' ? (
            <div className="field col-span-2" data-onboarding="provider-preset">
              <label className="field-label" htmlFor={fieldId('preset')}>
                {copy.preset}
              </label>
                <Select
                  id={fieldId('preset')}
                  value={followName ? 'custom' : draft.providerKey}
                  onChange={(value) => selectPreset(value)}
                  onSelect={(value) => selectPreset(value)}
                  options={[
                    // 选项值是稳定的英文标识，展示名按语言取：custom → 自定义 / Custom（WHTEST-1230）。
                    ...PROVIDER_PRESETS.map((preset) => ({ value: preset.key, label: providerKeyLabel(preset.key, language) })),
                  ]}
                />
            </div>
          ) : null}

          <div className="field" data-onboarding="provider-name">
            <label className="field-label" htmlFor={fieldId('name')}>
              {copy.providerName} <span className="req" aria-hidden="true">*</span>
            </label>
            <input
              className="input"
              id={fieldId('name')}
              type="text"
              required
              data-autofocus=""
              value={draft.name}
              aria-invalid={invalidField === 'pvdr-name' || undefined}
              placeholder={copy.providerNamePlaceholder}
              onChange={(event) => {
                const name = event.target.value;
                patch(
                  mode === 'create' && followName
                    ? { name, providerKey: deriveProviderKeyFromName(name) }
                    : { name },
                );
              }}
            />
          </div>

          <div className="field" data-onboarding="provider-protocol">
            <label className="field-label" htmlFor={fieldId('protocol')}>
              {copy.protocol}
            </label>
              <Select
                id={fieldId('protocol')}
                value={draft.protocol}
                onChange={(value) => selectProtocol(value)}
                onSelect={(value) => selectProtocol(value)}
                options={PROVIDER_PROTOCOLS.map((protocol) => ({ value: protocol, label: copy.protocolLabel(protocol) }))}
              />
          </div>

          <div className="field col-span-2" data-onboarding="provider-base-url">
            <label className="field-label" htmlFor={fieldId('base-url')}>
              {copy.baseUrl} <span className="req" aria-hidden="true">*</span>
            </label>
            <input
              className="input mono-sm"
              id={fieldId('base-url')}
              type="url"
              required
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={draft.baseUrl}
              aria-invalid={invalidField === 'pvdr-base-url' || undefined}
              placeholder="https://api.deepseek.com/v1"
              onChange={(event) => patch({ baseUrl: event.target.value })}
            />
          </div>

          <div className="field" data-onboarding="provider-api-key">
            <label className="field-label" htmlFor={fieldId('api-key')}>
              {copy.apiKey}
            </label>
            <div className="mcfg-secret-box">
              <Input
                className="mcfg-secret-field-input"
                id={fieldId('api-key')}
                type={showKey ? 'text' : 'password'}
                autoComplete="new-password"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                value={draft.apiKey}
                aria-describedby={initial && initial.hasApiKey ? fieldId('api-key-hint') : undefined}
                placeholder={
                  initial && initial.hasApiKey ? copy.apiKeyPlaceholderEdit : copy.apiKeyPlaceholderNew
                }
                onChange={(event) => patch({ apiKey: event.target.value })}
              />
              <button
                type="button"
                className="mcfg-secret-eye"
                aria-pressed={showKey}
                aria-label={showKey ? copy.hideKey : copy.showKey}
                title={showKey ? copy.hideKey : copy.showKey}
                onClick={() => setShowKey((prev) => !prev)}
              >
                <ModelConfigEyeIcon open={showKey} />
              </button>
            </div>
            {initial && initial.hasApiKey ? (
              <span className="field-hint" id={fieldId('api-key-hint')}>
                {copy.apiKeyHintEdit(initial.apiKeyMasked || '****')}
              </span>
            ) : null}
            {initial && initial.hasApiKey ? (
              <Checkbox

                className="mcfg-pvdr-clear-key"

                checked={draft.clearApiKey}

                onChange={(event) => patch({ clearApiKey: event.target.checked, apiKey: '' })}

              >

                {copy.clearKey}

              </Checkbox>
            ) : null}
          </div>

          <div className="field">
            <label className="field-label" htmlFor={fieldId('provider-key')}>
              {copy.providerKey}
            </label>
            <input
              className="input mono-sm"
              id={fieldId('provider-key')}
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              value={draft.providerKey}
              aria-describedby={fieldId('provider-key-hint')}
              onChange={(event) => {
                setFollowName(false);
                patch({ providerKey: event.target.value });
              }}
            />
            <span className="field-hint" id={fieldId('provider-key-hint')}>
              {copy.providerKeyHint}
            </span>
          </div>
        </div>

        <fieldset className="mcfg-fieldset">
          <legend className="mcfg-legend">{copy.customHeaders}</legend>
          <div className="mcfg-headers-head">
            <Button
              onClick={() => patch({ customHeaders: [...draft.customHeaders, createHeaderEntry()] })}
              disabled={draft.customHeaders.length >= 20}
            >
              <ModelConfigPlusIcon />
              {copy.addHeader}
            </Button>
          </div>
          {draft.customHeaders.length ? (
            <div className="mcfg-headers-list">
              {draft.customHeaders.map((entry) => {
                const keyId = 'pvdr-hdr-key-' + entry.id;
                const valId = 'pvdr-hdr-val-' + entry.id;
                const revealed = Boolean(revealedHeaders[entry.id]);
                return (
                  <div className="mcfg-header-row" key={entry.id}>
                    <Input
                      className="input"
                      id={keyId}
                      type="text"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      aria-label={copy.headerKeyPlaceholder}
                      aria-invalid={invalidField === keyId || undefined}
                      value={entry.key}
                      placeholder={copy.headerKeyPlaceholder}
                      onChange={(event) => updateHeader(entry.id, { key: event.target.value })}
                    />
                    <div className={invalidField === valId ? 'mcfg-secret-box is-invalid' : 'mcfg-secret-box'}>
                      <Input
                        className="mcfg-secret-field-input"
                        id={valId}
                        type={revealed ? 'text' : 'password'}
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        aria-label={copy.headerValuePlaceholder}
                        aria-invalid={invalidField === valId || undefined}
                        value={entry.value}
                        placeholder={
                          entry.maskedValue
                            ? copy.headerValueSavedPlaceholder(entry.maskedValue)
                            : copy.headerValuePlaceholder
                        }
                        onChange={(event) => updateHeader(entry.id, { value: event.target.value })}
                      />
                      <Button
                        className="mcfg-secret-eye"
                        aria-pressed={revealed}
                        aria-label={revealed ? copy.hideKey : copy.showKey}
                        title={revealed ? copy.hideKey : copy.showKey}
                        onClick={() =>
                          setRevealedHeaders((prev) => ({ ...prev, [entry.id]: !prev[entry.id] }))
                        }
                      >
                        <ModelConfigEyeIcon open={revealed} />
                      </Button>
                    </div>
                    <Button
                      className="btn-text-danger"
                      aria-label={copy.removeHeader}
                      title={copy.removeHeader}
                      onClick={() => removeHeader(entry.id)}
                      variant="text"
                      color="default"
                    >
                      <ModelConfigTrashIcon />
                    </Button>
                  </div>
                );
              })}
            </div>
          ) : null}
        </fieldset>

        {mode === 'create' ? (
          <fieldset className="mcfg-fieldset">
            <legend className="mcfg-legend">{copy.remoteLegend}</legend>
            <div className="mcfg-headers-head">
              <Button
                data-onboarding="provider-fetch-models"
                onClick={() => void loadRemote()}
                disabled={remoteBusy || !draft.baseUrl.trim()}
              >
                <ModelConfigRefreshIcon />
                {remoteBusy ? copy.fetchingModels : copy.fetchModels}
              </Button>
              {remote && remote.length ? (
                <div className="btn-group">
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    onClick={() => setSelected(remoteIds)}
                  >
                    {copy.selectAll}
                  </button>
                  <button type="button" className="btn btn-sm btn-ghost" onClick={() => setSelected([])}>
                    {copy.clearSelection}
                  </button>
                </div>
              ) : null}
            </div>
            <span className="field-hint">{copy.catalogDefaultsHint}</span>
            {remoteError ? (
              <div className="callout callout--danger mcfg-dialog-error" role="alert">
                {remoteError}
              </div>
            ) : null}
            {remote && remote.length === 0 ? <span className="field-hint">{copy.remoteEmpty}</span> : null}
            {remote && remote.length ? (
              <>
                <span className="field-hint">{copy.remoteHint(remote.length)}</span>
                <div className="mcfg-remote-grid" data-onboarding="provider-models">
                  {remote.map((item) => {
                    const checked = selected.includes(item.modelId);
                    return (
                      <Checkbox

                        key={item.modelId}

                        className={checked ? 'mcfg-remote-item is-on' : 'mcfg-remote-item'}

                        checked={checked}

                        onChange={() => toggleSelected(item.modelId)}

                      >

                        <p className="mcfg-remote-name">{item.name || item.modelId}</p>

                      </Checkbox>
                    );
                  })}
                </div>
              </>
            ) : null}
          </fieldset>
        ) : null}
      </form>
    </AppDialog>
  );
}
