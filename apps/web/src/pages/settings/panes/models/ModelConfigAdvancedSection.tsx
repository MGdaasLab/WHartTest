import { useState } from 'react';
import { useTheme } from '../../../../host';
import {
  countCustomizedAdvanced,
  createHeaderEntry,
  DEFAULT_MODEL_MAX_ITERS,
  formatMaxOutputTokens,
  MAX_MODEL_MAX_ITERS,
  MIN_MODEL_MAX_ITERS,
  resolveDraftMaxOutputCeiling,
  type AiModelDraft,
  type AiModelRecord,
  type CustomHeaderEntry,
} from './ModelConfigApi';
import { MODEL_EDITOR_COPY } from './ModelConfigEditorCopy';
import { ModelConfigEyeIcon, ModelConfigPlusIcon, ModelConfigTrashIcon } from './ModelConfigIcons';
import type { CatalogTrackedField } from './ModelConfigLimits';
import { Button, Collapse, Input, Select, Switch, Tag } from 'antd';


export interface ModelConfigAdvancedSectionProps {
  open: boolean;
  onToggleOpen: (open: boolean) => void;
  draft: AiModelDraft;
  allModels: AiModelRecord[];
  editingId: string | null;
  invalidFieldId: string | null;
  autoFilledFields?: ReadonlySet<CatalogTrackedField>;
  onPatch: (partial: Partial<AiModelDraft>) => void;
}

/** 可折叠的「高级参数」区块（AntD Collapse + 分组 <fieldset>），默认收起以保持弹窗简洁。 */
export function ModelConfigAdvancedSection({
  open,
  onToggleOpen,
  draft,
  allModels,
  editingId,
  invalidFieldId,
  autoFilledFields,
  onPatch,
}: ModelConfigAdvancedSectionProps) {
  const { language } = useTheme();
  const copy = MODEL_EDITOR_COPY[language] ?? MODEL_EDITOR_COPY.zh;
  const [revealedHeaders, setRevealedHeaders] = useState<Record<string, boolean>>({});

  const isChat = draft.modelType === 'chat';
  const maxOutputAutoFilled = Boolean(isChat && autoFilledFields?.has('maxOutput'));
  const customizedCount = countCustomizedAdvanced(draft);
  const maxOutputCeiling = formatMaxOutputTokens(resolveDraftMaxOutputCeiling(draft));
  const fallbackCandidates = allModels.filter(
    (item) =>
      item.id !== editingId &&
      (item.modelType === 'embedding' ? 'embedding' : 'chat') === draft.modelType &&
      (item.enabled || (draft.fallbackEnabled && item.id === draft.fallbackModel)),
  );
  const enabledFallbackCandidates = fallbackCandidates.filter((item) => item.enabled);

  const updateHeader = (id: string, partial: Partial<CustomHeaderEntry>) => {
    onPatch({
      customHeaders: draft.customHeaders.map((entry) => (entry.id === id ? { ...entry, ...partial } : entry)),
    });
  };

  const addHeader = () => {
    onPatch({ customHeaders: [...draft.customHeaders, createHeaderEntry()] });
  };

  const removeHeader = (id: string) => {
    onPatch({ customHeaders: draft.customHeaders.filter((entry) => entry.id !== id) });
    setRevealedHeaders((prev) => {
      if (!prev[id]) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  };

  const toggleRevealHeader = (id: string) => {
    setRevealedHeaders((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <Collapse
      className={maxOutputAutoFilled ? 'mcfg-advanced col-span-2 is-autofilled' : 'mcfg-advanced col-span-2'}
      data-autofilled={maxOutputAutoFilled ? 'true' : undefined}
      activeKey={open ? ['advanced'] : []}
      onChange={(keys) => onToggleOpen(Array.isArray(keys) ? keys.includes('advanced') : keys === 'advanced')}
      items={[
        {
          key: 'advanced',
          label: (
            <span className="mcfg-advanced-summary">
              <span className="mcfg-advanced-title">{copy.advancedTitle}</span>
              {customizedCount > 0 ? (
                <Tag color="processing" className="tag tag--accent mcfg-advanced-badge">{copy.advancedCustomized(customizedCount)}</Tag>
              ) : null}
            </span>
          ),
          children: (
            <div className="mcfg-advanced-body">
        {isChat ? (
          <fieldset className="mcfg-fieldset">
            <legend className="mcfg-legend">{copy.samplingLegend}</legend>
            <div className="mcfg-sampling-grid">
              <div className="field">
                <label className="field-label" htmlFor="mcfg-temperature">
                  {copy.temperature}
                </label>
                <Input
                  className="input"
                  id="mcfg-temperature"
                  name="temperature"
                  type="text"
                  inputMode="decimal"
                  value={draft.temperature}
                  aria-invalid={invalidFieldId === 'mcfg-temperature' || undefined}
                  onChange={(event) => onPatch({ temperature: event.target.value })}
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor="mcfg-top-p">
                  {copy.topP}
                </label>
                <Input
                  className="input"
                  id="mcfg-top-p"
                  name="topP"
                  type="text"
                  inputMode="decimal"
                  value={draft.topP}
                  aria-invalid={invalidFieldId === 'mcfg-top-p' || undefined}
                  onChange={(event) => onPatch({ topP: event.target.value })}
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor="mcfg-max-output">
                  {copy.maxOutput}
                </label>
                <Input
                  className={maxOutputAutoFilled ? 'input is-autofilled' : 'input'}
                  id="mcfg-max-output"
                  name="maxOutput"
                  type="text"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  placeholder="8192"
                  data-autofilled={maxOutputAutoFilled ? 'true' : undefined}
                  value={draft.maxOutput}
                  aria-describedby="mcfg-max-output-hint"
                  aria-invalid={invalidFieldId === 'mcfg-max-output' || undefined}
                  onChange={(event) => onPatch({ maxOutput: event.target.value })}
                />
                <span className="field-hint" id="mcfg-max-output-hint">
                  {copy.maxOutputHint(maxOutputCeiling)}
                </span>
              </div>
            </div>
          </fieldset>
        ) : null}

        <fieldset className="mcfg-fieldset">
          <legend className="mcfg-legend">{isChat ? copy.runtimeLegend : copy.runtimeLegendEmbedding}</legend>
          <div className="mcfg-advanced-grid">
            {isChat ? (
              <div className="field">
                <label className="field-label" htmlFor="mcfg-max-iters">
                  {copy.maxIters}
                </label>
                <Input
                  className="input"
                  id="mcfg-max-iters"
                  name="maxIters"
                  type="number"
                  inputMode="numeric"
                  min={MIN_MODEL_MAX_ITERS}
                  max={MAX_MODEL_MAX_ITERS}
                  step={1}
                  placeholder={copy.maxItersPlaceholder(DEFAULT_MODEL_MAX_ITERS)}
                  value={draft.maxIters}
                  aria-invalid={invalidFieldId === 'mcfg-max-iters' || undefined}
                  onChange={(event) => onPatch({ maxIters: event.target.value })}
                />
              </div>
            ) : null}

            <div className="field">
              <label className="field-label" htmlFor="mcfg-timeout">
                {copy.timeout}
              </label>
              <Input
                className="input"
                id="mcfg-timeout"
                name="timeout"
                type="text"
                inputMode="numeric"
                value={draft.timeout}
                aria-invalid={invalidFieldId === 'mcfg-timeout' || undefined}
                onChange={(event) => onPatch({ timeout: event.target.value })}
              />
            </div>

            <div className="field">
              <label className="field-label" htmlFor="mcfg-concurrency">
                {copy.concurrency}
              </label>
              <Input
                className="input"
                id="mcfg-concurrency"
                name="concurrency"
                type="text"
                inputMode="numeric"
                value={draft.concurrency}
                aria-invalid={invalidFieldId === 'mcfg-concurrency' || undefined}
                onChange={(event) => onPatch({ concurrency: event.target.value })}
              />
            </div>
          </div>
        </fieldset>

        <fieldset className="mcfg-fieldset">
          <legend className="mcfg-legend">{copy.fallbackLegend}</legend>
          <div className="mcfg-fallback-row">
            <div
              className={
                enabledFallbackCandidates.length === 0 && !draft.fallbackEnabled
                  ? 'mcfg-toggle-tile is-disabled'
                  : draft.fallbackEnabled
                    ? 'mcfg-toggle-tile is-on'
                    : 'mcfg-toggle-tile'
              }
            >
              <span>{copy.fallbackEnabled}</span>
              <Switch
                checked={draft.fallbackEnabled}
                aria-label={copy.fallbackEnabled}
                disabled={enabledFallbackCandidates.length === 0 && !draft.fallbackEnabled}
                onChange={(checked) =>
                  onPatch({
                    fallbackEnabled: checked,
                    fallbackModel:
                      checked && !draft.fallbackModel && enabledFallbackCandidates[0]
                        ? enabledFallbackCandidates[0].id
                        : draft.fallbackModel,
                  })
                }
              />
            </div>
            {draft.fallbackEnabled ? (
              <div className="field mcfg-fallback-select">
                <label className="field-label" htmlFor="mcfg-fallback-model">
                  {copy.fallbackModel} <span className="req" aria-hidden="true">*</span>
                </label>
                  <Select
                    className="select"
                    id="mcfg-fallback-model"
                    value={draft.fallbackModel}
                    aria-invalid={invalidFieldId === 'mcfg-fallback-model' || undefined}
                    onChange={(value) => onPatch({ fallbackModel: value })}
                  >
                    <Select.Option value="">{copy.fallbackPlaceholder}</Select.Option>
                    {fallbackCandidates.map((item) => (
                      <Select.Option key={item.id} value={item.id} disabled={!item.enabled}>
                        {item.name}
                        {item.enabled ? '' : `（${copy.disabledTag}）`}
                      </Select.Option>
                    ))}
                  </Select>
              </div>
            ) : enabledFallbackCandidates.length === 0 ? (
              <span className="field-hint">{copy.fallbackEmpty}</span>
            ) : null}
          </div>
        </fieldset>

        {isChat ? (
          <div className="field">
            <label className="field-label" htmlFor="mcfg-system-prompt">
              {copy.systemPrompt}
            </label>
            <Input.TextArea
              className="textarea mcfg-system-prompt"
              id="mcfg-system-prompt"
              name="systemPrompt"
              rows={3}
              value={draft.systemPrompt}
              placeholder={copy.systemPromptPlaceholder}
              aria-invalid={invalidFieldId === 'mcfg-system-prompt' || undefined}
              onChange={(event) => onPatch({ systemPrompt: event.target.value })}
            />
          </div>
        ) : null}

        <fieldset className="mcfg-fieldset">
          <legend className="mcfg-legend">{copy.customHeaders}</legend>
          <div className="mcfg-headers-head">
            <Button
              htmlType="button"
              className="btn mcfg-addon-btn mcfg-add-header-btn"
              onClick={addHeader}
              disabled={draft.customHeaders.length >= 20}
            >
              <ModelConfigPlusIcon />
              {copy.addHeader}
            </Button>
          </div>
          {draft.customHeaders.length > 0 ? (
            <div className="mcfg-headers-list">
              {draft.customHeaders.map((entry) => {
                const revealed = Boolean(revealedHeaders[entry.id]);
                const keyId = `mcfg-hdr-key-${entry.id}`;
                const valId = `mcfg-hdr-val-${entry.id}`;
                return (
                  <div className="mcfg-header-row" key={entry.id}>
                    <Input
                      className="input mono-sm"
                      id={keyId}
                      type="text"
                      autoCorrect="off"
                      autoCapitalize="none"
                      spellCheck={false}
                      aria-label={copy.headerKeyPlaceholder}
                      aria-invalid={invalidFieldId === keyId || undefined}
                      value={entry.key}
                      placeholder={copy.headerKeyPlaceholder}
                      onChange={(event) => updateHeader(entry.id, { key: event.target.value })}
                    />
                    <div
                      className={
                        invalidFieldId === valId ? 'mcfg-secret-box is-invalid' : 'mcfg-secret-box'
                      }
                    >
                      <Input
                        className="mcfg-secret-field mono-sm"
                        id={valId}
                        type={revealed ? 'text' : 'password'}
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        aria-label={copy.headerValuePlaceholder}
                        aria-invalid={invalidFieldId === valId || undefined}
                        value={entry.value}
                        placeholder={
                          entry.maskedValue
                            ? copy.headerValueSavedPlaceholder(entry.maskedValue)
                            : copy.headerValuePlaceholder
                        }
                        onChange={(event) => updateHeader(entry.id, { value: event.target.value })}
                      />
                      <Button
                        htmlType="button"
                        className="mcfg-secret-eye"
                        aria-pressed={revealed}
                        aria-label={revealed ? copy.hideKey : copy.showKey}
                        title={revealed ? copy.hideKey : copy.showKey}
                        onClick={() => toggleRevealHeader(entry.id)}
                      >
                        <ModelConfigEyeIcon open={revealed} />
                      </Button>
                    </div>
                    <Button
                      htmlType="button"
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
            </div>
          ),
        },
      ]}
    />
  );
}
