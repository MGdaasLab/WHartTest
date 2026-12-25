import React, { useEffect, useId, useRef, useState } from 'react';
import { Button, Checkbox, Input, Select } from 'antd';
import { useTheme } from '../../../../host';
import { AppDialog } from '../../../../host/AppDialog';
import {
  MODEL_PROTOCOLS,
  PROTOCOL_DEFAULTS,
  formatMaxOutputTokens,
  isProtocol,
  parseMaxOutputTokens,
  protocolLabel,
  resolveDraftMaxOutputCeiling,
  validateDraftDetail,
  type AiModelDraft,
  type AiModelRecord,
  type FetchModelsResult,
  type ModelProtocol,
  type ModelTestResult,
} from './ModelConfigApi';
import { ModelConfigAdvancedSection } from './ModelConfigAdvancedSection';
import {
  buildCatalogPatch,
  hasCatalogDifferences,
  suggestDefaultModelName,
  summarizeCatalogRecommendation,
  type CatalogTrackedField,
} from './ModelConfigLimits';
import { MODEL_EDITOR_COPY } from './ModelConfigEditorCopy';
import { ModelConfigEyeIcon, ModelConfigPlayIcon, ModelConfigRefreshIcon } from './ModelConfigIcons';
import { ModelConfigLevelPicker } from './ModelConfigLevelPicker';
import { providerKeyLabel } from './ProviderCopy';
import {
  loadProviderPreset,
  useModelCatalogLookup,
  useModelDraftTest,
  useRemoteModels,
} from './ModelConfigUseProbes';
import './ModelConfigPane.css';

export interface ModelConfigEditorProps {
  open: boolean;
  mode: 'create' | 'edit';
  initial: AiModelDraft;
  providers: string[];
  allModels: AiModelRecord[];
  editing: AiModelRecord | null;
  saving: boolean;
  error: string | null;
  onClose: () => void;
  onSubmit: (draft: AiModelDraft) => void;
  /** 项目私有模型复用时隐藏全局「设为默认」开关（项目默认对话模型在抽屉里单独指定）。 */
  hideDefaultToggle?: boolean;
  /** 覆盖弹窗标题（缺省使用平台模型标题）。 */
  createTitle?: string;
  editTitle?: string;
  /** 自定义草稿连通性探测与远端模型拉取（项目私有模型走 /api/v1/projects/{id}/models/*）。 */
  onTestDraft?: (draft: AiModelDraft) => Promise<ModelTestResult>;
  onFetchRemoteModels?: (draft: AiModelDraft) => Promise<FetchModelsResult>;
  /**
   * 是否展示弹窗里的「测试连接」（缺省 true，调用方所在页面的写能力位已覆盖）。
   * 模型池传 ai.model.test（docs/PERMISSION-ACTIONS.md §2）；项目私有模型随项目策略管理点。
   */
  canTest?: boolean;
}

const CUSTOM_PROVIDER_VALUE = '__custom__';

/** 新增 / 编辑模型：使用原生 <AppDialog>，基础项直出、等高对齐，高级参数收纳于默认折叠区。 */
export function ModelConfigEditor(props: ModelConfigEditorProps) {
  const {
    open,
    mode,
    initial,
    providers,
    allModels,
    editing,
    saving,
    error,
    onClose,
    onSubmit,
    hideDefaultToggle = false,
    createTitle,
    editTitle,
    onTestDraft,
    onFetchRemoteModels,
    canTest = true,
  } = props;
  const { language } = useTheme();
  const copy = MODEL_EDITOR_COPY[language] ?? MODEL_EDITOR_COPY.zh;
  const formId = useId();
  const [draft, setDraft] = useState<AiModelDraft>(initial);
  const [extraLevels, setExtraLevels] = useState<string[]>(initial.reasoningLevels);
  const [customProviderMode, setCustomProviderMode] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [showApiKey, setShowApiKey] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [invalidFieldId, setInvalidFieldId] = useState<string | null>(null);
  const [levelsBusy, setLevelsBusy] = useState(false);
  const [levelsHint, setLevelsHint] = useState<string | null>(null);
  const [catalogFeedback, setCatalogFeedback] = useState<'auto' | 'applied' | null>(null);
  const [autoFilledFields, setAutoFilledFields] = useState<ReadonlySet<CatalogTrackedField>>(() => new Set());
  const touchedFieldsRef = useRef<Set<CatalogTrackedField>>(new Set());
  const nameTouchedRef = useRef<boolean>(mode === 'edit' || Boolean(initial.name.trim()));
  const autoAppliedKeyRef = useRef<string | null>(null);
  const draftRef = useRef<AiModelDraft>(draft);
  draftRef.current = draft;
  const test = useModelDraftTest(draft, onTestDraft);
  const remote = useRemoteModels(draft, onFetchRemoteModels);
  const catalog = useModelCatalogLookup(open, draft.modelId, draft.provider);

  const computeDefaultName = (next: { provider?: string; modelId?: string; catalogName?: string }): string =>
    suggestDefaultModelName({
      provider: next.provider,
      modelId: next.modelId,
      catalogName: next.catalogName,
      existingNames: allModels.map((model) => model.name),
      fallbackBase: copy.defaultModelNameFallback,
    });

  useEffect(() => {
    if (!open) return;
    const shouldSeedName = mode === 'create' && !initial.name.trim();
    nameTouchedRef.current = !shouldSeedName;
    const nextInitial = shouldSeedName
      ? {
          ...initial,
          name: suggestDefaultModelName({
            provider: initial.provider,
            modelId: initial.modelId,
            existingNames: allModels.map((model) => model.name),
            fallbackBase: copy.defaultModelNameFallback,
          }),
        }
      : initial;
    setDraft(nextInitial);
    setExtraLevels(initial.reasoningLevels);
    setCustomProviderMode(Boolean(initial.provider) && !providers.includes(initial.provider));
    setAdvancedOpen(false);
    setShowApiKey(false);
    setLocalError(null);
    setInvalidFieldId(null);
    setLevelsHint(null);
    setCatalogFeedback(null);
    setAutoFilledFields(new Set());
    touchedFieldsRef.current.clear();
    autoAppliedKeyRef.current = null;
    test.reset();
    remote.reset();
    catalog.reset();
    // 只在打开或切换编辑对象时重置草稿，避免输入过程中被父级刷新覆盖。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initial]);

  useEffect(() => {
    const rec = catalog.recommendation;
    if (!rec) {
      setCatalogFeedback(null);
      setAutoFilledFields(new Set());
      autoAppliedKeyRef.current = null;
      return;
    }
    const recKey = `${rec.matchedProvider ?? ''}:${rec.matchedModelId}`;
    if (mode === 'create' && autoAppliedKeyRef.current !== recKey) {
      autoAppliedKeyRef.current = recKey;
      const { patch: recPatch, appliedFields } = buildCatalogPatch(
        draftRef.current,
        rec,
        touchedFieldsRef.current,
      );
      const suggestedName =
        !nameTouchedRef.current && rec.name?.trim()
          ? computeDefaultName({
              provider: draftRef.current.provider,
              modelId: draftRef.current.modelId,
              catalogName: rec.name,
            })
          : null;
      if (appliedFields.length > 0 || (suggestedName && suggestedName !== draftRef.current.name)) {
        if (recPatch.reasoningLevels?.length) setExtraLevels(recPatch.reasoningLevels);
        setDraft((prev) => ({
          ...prev,
          ...recPatch,
          ...(suggestedName ? { name: suggestedName } : {}),
        }));
      }
      if (appliedFields.length > 0) {
        setAutoFilledFields(new Set(appliedFields));
        setCatalogFeedback('auto');
      } else {
        setAutoFilledFields(new Set());
        setCatalogFeedback(null);
      }
      return;
    }
    if (mode === 'edit' && autoAppliedKeyRef.current !== recKey) {
      autoAppliedKeyRef.current = recKey;
      setAutoFilledFields(new Set());
      setCatalogFeedback(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [catalog.recommendation, mode]);

  const markTouched = (...fields: CatalogTrackedField[]) => {
    for (const field of fields) touchedFieldsRef.current.add(field);
    setAutoFilledFields((prev) => {
      if (prev.size === 0 || !fields.some((field) => prev.has(field))) return prev;
      const next = new Set(prev);
      for (const field of fields) next.delete(field);
      return next;
    });
  };

  const patch = (partial: Partial<AiModelDraft>) => {
    setDraft((prev) => ({ ...prev, ...partial }));
    if (localError) {
      setLocalError(null);
      setInvalidFieldId(null);
    }
  };

  const patchAdvanced = (partial: Partial<AiModelDraft>) => {
    if ('maxOutput' in partial) markTouched('maxOutput');
    patch(partial);
  };

  const applyCatalogRecommendation = () => {
    const rec = catalog.recommendation;
    if (!rec) return;
    const { patch: recPatch, appliedFields } = buildCatalogPatch(draft, rec);
    if (appliedFields.length > 0) {
      if (recPatch.reasoningLevels?.length) setExtraLevels(recPatch.reasoningLevels);
      patch(recPatch);
      setAutoFilledFields((prev) => new Set([...prev, ...appliedFields]));
    }
    setCatalogFeedback('applied');
  };

  const providerSelectValue = customProviderMode
    ? CUSTOM_PROVIDER_VALUE
    : providers.includes(draft.provider)
      ? draft.provider
      : CUSTOM_PROVIDER_VALUE;

  const changeProtocol = (protocol: ModelProtocol) => {
    const preset = PROTOCOL_DEFAULTS[protocol];
    setLevelsHint(null);
    setCustomProviderMode(false);
    setAutoFilledFields(new Set());
    autoAppliedKeyRef.current = null;
    const autoNamePatch =
      mode === 'create' && !nameTouchedRef.current
        ? { name: computeDefaultName({ provider: preset.provider, modelId: draft.modelId }) }
        : {};
    patch({
      ...autoNamePatch,
      protocol,
      provider: preset.provider,
      baseUrl: preset.baseUrl,
      contextWindow: preset.contextWindow,
      reasoningLevels: draft.modelType === 'embedding' ? [] : [...preset.levels],
      defaultReasoningLevel: draft.modelType === 'embedding' ? '' : preset.levels[1] || preset.levels[0],
    });
  };

  const changeProvider = async (value: string) => {
    if (value === CUSTOM_PROVIDER_VALUE) {
      setCustomProviderMode(true);
      setLevelsHint(null);
      setAutoFilledFields(new Set());
      autoAppliedKeyRef.current = null;
      if (providers.includes(draft.provider)) {
        const autoNamePatch =
          mode === 'create' && !nameTouchedRef.current
            ? { name: computeDefaultName({ provider: '', modelId: draft.modelId }) }
            : {};
        patch({ ...autoNamePatch, provider: '' });
      }
      return;
    }
    setCustomProviderMode(false);
    setAutoFilledFields(new Set());
    autoAppliedKeyRef.current = null;
    const autoNamePatch =
      mode === 'create' && !nameTouchedRef.current
        ? { name: computeDefaultName({ provider: value, modelId: draft.modelId }) }
        : {};
    patch({ ...autoNamePatch, provider: value });
    setLevelsBusy(true);
    setLevelsHint(null);
    const outcome = await loadProviderPreset(value, draft.modelId);
    setLevelsBusy(false);
    if (!outcome.preset) {
      setLevelsHint(outcome.error || copy.providerHintFailed);
      return;
    }
    const nextProtocol = isProtocol(outcome.preset.protocol) ? outcome.preset.protocol : draft.protocol;
    const levels = outcome.preset.levels.length ? outcome.preset.levels : PROTOCOL_DEFAULTS[nextProtocol].levels;
    const nextCtxWindow = outcome.preset.contextWindow || draft.contextWindow;
    const ceiling = resolveDraftMaxOutputCeiling({
      contextWindow: nextCtxWindow,
    });
    const currentMaxOut = parseMaxOutputTokens(draft.maxOutput) ?? 8192;
    const nextMaxOut =
      mode === 'create' && typeof outcome.preset.defaultMaxOutput === 'number'
        ? Math.min(outcome.preset.defaultMaxOutput, ceiling)
        : Math.min(currentMaxOut, ceiling);
    setExtraLevels(levels);
    patch({
      protocol: nextProtocol,
      baseUrl: outcome.preset.baseUrl || draft.baseUrl,
      contextWindow: nextCtxWindow,
      maxOutput: draft.modelType === 'chat' ? formatMaxOutputTokens(nextMaxOut) : draft.maxOutput,
      reasoningLevels: draft.modelType === 'embedding' ? [] : levels,
      defaultReasoningLevel:
        draft.modelType === 'embedding'
          ? ''
          : levels.includes(outcome.preset.defaultLevel)
            ? outcome.preset.defaultLevel
            : levels[0],
    });
  };

  const changeModelId = (nextModelId: string) => {
    const autoNamePatch =
      mode === 'create' && !nameTouchedRef.current
        ? { name: computeDefaultName({ provider: draft.provider, modelId: nextModelId }) }
        : {};
    patch({ ...autoNamePatch, modelId: nextModelId });
  };

  const changeModelType = (nextType: 'chat' | 'embedding') => {
    markTouched('modelType');
    if (nextType === 'embedding') {
      patch({
        modelType: 'embedding',
        supportsTools: false,
        supportsVision: false,
        fallbackModel: '',
        fallbackEnabled: false,
      });
      return;
    }
    const fallbackLevels = extraLevels.length ? extraLevels : PROTOCOL_DEFAULTS[draft.protocol].levels;
    const levels = draft.reasoningLevels.length ? draft.reasoningLevels : [...fallbackLevels];
    patch({
      modelType: 'chat',
      reasoningLevels: levels,
      defaultReasoningLevel:
        draft.defaultReasoningLevel && levels.includes(draft.defaultReasoningLevel)
          ? draft.defaultReasoningLevel
          : levels[1] || levels[0] || '',
      supportsTools: true,
      fallbackModel: '',
      fallbackEnabled: false,
    });
  };

  const toggleLevel = (level: string) => {
    markTouched('reasoningLevels');
    setDraft((prev) => {
      const next = prev.reasoningLevels.includes(level)
        ? prev.reasoningLevels.filter((item) => item !== level)
        : [...prev.reasoningLevels, level];
      return {
        ...prev,
        reasoningLevels: next,
        defaultReasoningLevel: next.includes(prev.defaultReasoningLevel)
          ? prev.defaultReasoningLevel
          : next[0] || '',
      };
    });
    if (localError) {
      setLocalError(null);
      setInvalidFieldId(null);
    }
  };

  const focusField = (fieldId?: string) => {
    if (!fieldId) return;
    window.requestAnimationFrame(() => {
      const el = document.getElementById(fieldId);
      el?.focus();
      el?.scrollIntoView({ block: 'nearest' });
    });
  };

  const handleSubmit = (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (customProviderMode && !draft.provider.trim()) {
      setLocalError(copy.errCustomProvider);
      setInvalidFieldId('mcfg-provider-custom');
      focusField('mcfg-provider-custom');
      return;
    }
    const failure = validateDraftDetail(draft, language);
    if (failure) {
      setLocalError(failure.message);
      setInvalidFieldId(failure.fieldId ?? null);
      if (failure.inAdvanced) setAdvancedOpen(true);
      focusField(failure.fieldId);
      return;
    }
    setLocalError(null);
    setInvalidFieldId(null);
    onSubmit(draft);
  };

  const shownError = localError || error || test.error;
  const testOk = test.result?.ok;
  const shownTest = test.result;
  const providerStatusHint = levelsBusy ? copy.providerHintBusy : levelsHint;
  const catalogRec = catalog.recommendation;
  const catalogSummary = catalogRec
    ? summarizeCatalogRecommendation(catalogRec, {
        contextSuffix: copy.catalogContextSuffix,
        outputSuffix: copy.catalogOutputSuffix,
        visionTag: copy.catalogVisionTag,
        toolsTag: copy.catalogToolsTag,
        reasoningTag: copy.catalogReasoningTag,
        embeddingTag: copy.catalogEmbeddingTag,
      })
    : '';
  const catalogHasDiff = catalogRec ? hasCatalogDifferences(draft, catalogRec) : false;
  // 「应用推荐值」常驻：只要推荐规格可用就显示提示条与按钮，不随 catalogHasDiff 消失——
  // 应用是幂等的（手改字段被覆盖回推荐值、已一致的重填无害），用户随时可手动触发。
  const showCatalogHint = Boolean(catalogRec && catalogSummary);

  const footer = (
    <div className="mcfg-editor-footer">
      {canTest ? (
        <Button
          onClick={() => void test.run()}
          disabled={test.testing || saving}
          color="default"
        >
          <ModelConfigPlayIcon />
          {test.testing ? copy.testingConnection : copy.testConnection}
        </Button>
      ) : null}
      <div className="mcfg-editor-actions">
        <button className="btn" type="button" onClick={onClose} disabled={saving}>
          {copy.cancel}
        </button>
        <button className="btn btn-primary" type="submit" form={formId} disabled={saving}>
          {saving ? copy.saving : mode === 'create' ? copy.createAction : copy.saveAction}
        </button>
      </div>
    </div>
  );

  return (
    <AppDialog
      open={open}
      onClose={onClose}
      title={mode === 'create' ? (createTitle || copy.createTitle) : (editTitle || copy.editTitle)}
      size="lg"
      busy={saving || test.testing}
      footer={footer}
    >
      <form className="mcfg-editor-form" id={formId} onSubmit={handleSubmit} noValidate>
        {shownError ? (
          <div className="callout callout--danger mcfg-dialog-error" role="alert">
            {shownError}
          </div>
        ) : null}
        {shownTest ? (
          <div
            className={testOk ? 'callout mcfg-test-result' : 'callout callout--danger mcfg-test-result'}
            role="status"
          >
            {shownTest.message}
          </div>
        ) : null}

        <div className="form-grid mcfg-editor-grid">
          <div className="field">
            <label className="field-label" htmlFor="mcfg-protocol">
              {copy.protocol} <span className="req" aria-hidden="true">*</span>
            </label>
              <Select
                id="mcfg-protocol"
                value={draft.protocol}
                onChange={(value) => changeProtocol(value as ModelProtocol)}
                options={MODEL_PROTOCOLS.map((protocol) => ({ value: protocol, label: protocolLabel(protocol, language) }))}
              />
          </div>

          <div className="field">
            <label className="field-label" htmlFor="mcfg-provider">
              {copy.provider}
            </label>
            <div className={customProviderMode ? 'mcfg-provider-row is-custom' : 'mcfg-provider-row'}>
              <div className="mcfg-provider-select-wrap">
                <Select
                  id="mcfg-provider"
                  value={providerSelectValue}
                  disabled={levelsBusy}
                  onChange={(value) => void changeProvider(value)}
                  options={[
                    // 选项值是稳定的英文标识，展示名按语言取（WHTEST-1230：custom → 自定义 / Custom）。
                    ...providers.map((provider) => ({ value: provider, label: providerKeyLabel(provider, language) })),
                    { value: CUSTOM_PROVIDER_VALUE, label: copy.customProviderOption },
                  ]}
                />
              </div>
              {customProviderMode ? (
                <input
                  className="input mcfg-provider-custom-input"
                  id="mcfg-provider-custom"
                  name="customProvider"
                  type="text"
                  autoCorrect="off"
                  autoCapitalize="none"
                  spellCheck={false}
                  aria-label={copy.customProviderAria}
                  aria-invalid={invalidFieldId === 'mcfg-provider-custom' || undefined}
                  value={draft.provider}
                  placeholder={copy.customProviderPlaceholder}
                  onChange={(event) => {
                    const nextProvider = event.target.value;
                    const autoNamePatch =
                      mode === 'create' && !nameTouchedRef.current
                        ? { name: computeDefaultName({ provider: nextProvider, modelId: draft.modelId }) }
                        : {};
                    patch({ ...autoNamePatch, provider: nextProvider });
                  }}
                />
              ) : null}
            </div>
            {providerStatusHint ? <span className="field-hint">{providerStatusHint}</span> : null}
          </div>

          <div className="field">
            <label className="field-label" htmlFor="mcfg-name">
              {copy.name} <span className="req" aria-hidden="true">*</span>
            </label>
            <input
              className="input"
              id="mcfg-name"
              name="name"
              type="text"
              required
              data-autofocus=""
              aria-invalid={invalidFieldId === 'mcfg-name' || undefined}
              value={draft.name}
              placeholder={copy.namePlaceholder}
              onChange={(event) => {
                nameTouchedRef.current = true;
                patch({ name: event.target.value });
              }}
            />
          </div>

          <div className="field">
            <label className="field-label" htmlFor="mcfg-model-id">
              {copy.modelId} <span className="req" aria-hidden="true">*</span>
            </label>
            <div className="mcfg-addon-row">
              <input
                className="input"
                id="mcfg-model-id"
                name="modelId"
                type="text"
                required
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                aria-invalid={invalidFieldId === 'mcfg-model-id' || undefined}
                value={draft.modelId}
                placeholder={copy.modelIdPlaceholder}
                onChange={(event) => changeModelId(event.target.value)}
              />
              <button
                className="btn mcfg-addon-btn"
                type="button"
                onClick={() => void remote.load()}
                disabled={remote.busy || !draft.baseUrl.trim()}
              >
                <ModelConfigRefreshIcon />
                {remote.busy ? copy.fetchingModels : copy.fetchModels}
              </button>
            </div>
            {showCatalogHint ? (
              <div className="mcfg-catalog-hint" role="status" aria-live="polite">
                <span className="mcfg-catalog-text">
                  {catalogFeedback === 'applied' && !catalogHasDiff
                    ? copy.catalogApplied
                    : catalogFeedback === 'auto'
                      ? copy.catalogAutoFilled(catalogSummary)
                      : copy.catalogRecommended(catalogSummary)}
                </span>
                <button type="button" className="mcfg-catalog-apply" onClick={applyCatalogRecommendation}>
                  {copy.catalogApplyAction}
                </button>
              </div>
            ) : null}
            {remote.hint ? (
              <div className="mcfg-remote-hint">
                <span className="field-hint">{remote.hint}</span>
                {remote.models.length ? (
                    <Select
                      className="mcfg-remote-select"
                      aria-label={copy.remoteSelectAria}
                      value=""
                      onChange={(value) => changeModelId(value)}
                      options={[
                        { value: '', label: copy.remoteSelectPlaceholder },
                        ...remote.models.map((model) => ({ value: model, label: model })),
                      ]}
                    />
                ) : null}
              </div>
            ) : null}
          </div>

          <div className="field col-span-2">
            <label className="field-label" htmlFor="mcfg-base-url">
              {copy.baseUrl} <span className="req" aria-hidden="true">*</span>
            </label>
            <input
              className="input mono-sm"
              id="mcfg-base-url"
              name="baseUrl"
              type="url"
              required
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              aria-invalid={invalidFieldId === 'mcfg-base-url' || undefined}
              value={draft.baseUrl}
              placeholder="https://api.deepseek.com/v1"
              onChange={(event) => patch({ baseUrl: event.target.value })}
            />
          </div>

          <div className="field">
            <label className="field-label" htmlFor="mcfg-api-key">
              {copy.apiKey}
            </label>
            <div className="mcfg-secret-box">
              <Input
                id="mcfg-api-key"
                name="apiKey"
                type={showApiKey ? 'text' : 'password'}
                autoComplete="new-password"
                autoCorrect="off"
                autoCapitalize="none"
                spellCheck={false}
                aria-describedby={editing && editing.hasApiKey ? 'mcfg-api-key-hint' : undefined}
                value={draft.apiKey}
                placeholder={editing && editing.hasApiKey ? copy.apiKeyPlaceholderEdit : copy.apiKeyPlaceholderNew}
                onChange={(event) => patch({ apiKey: event.target.value })}
              />
              <button
                type="button"
                className="mcfg-secret-eye"
                aria-pressed={showApiKey}
                aria-label={showApiKey ? copy.hideKey : copy.showKey}
                title={showApiKey ? copy.hideKey : copy.showKey}
                onClick={() => setShowApiKey((prev) => !prev)}
              >
                <ModelConfigEyeIcon open={showApiKey} />
              </button>
            </div>
            {editing && editing.hasApiKey ? (
              <span className="field-hint" id="mcfg-api-key-hint">
                {copy.apiKeyHintEdit(editing.apiKeyMasked || '****')}
              </span>
            ) : null}
          </div>

          <div className="field">
            <label className="field-label" htmlFor="mcfg-context">
              {copy.contextWindow}
            </label>
            <input
              className={autoFilledFields.has('contextWindow') ? 'input is-autofilled' : 'input'}
              id="mcfg-context"
              name="contextWindow"
              type="text"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              data-autofilled={autoFilledFields.has('contextWindow') ? 'true' : undefined}
              value={draft.contextWindow}
              placeholder={copy.contextWindowPlaceholder}
              onChange={(event) => {
                markTouched('contextWindow');
                patch({ contextWindow: event.target.value });
              }}
            />
          </div>

          {draft.modelType === 'chat' ? (
            <ModelConfigLevelPicker
              extraOptions={extraLevels}
              selected={draft.reasoningLevels}
              defaultLevel={draft.defaultReasoningLevel}
              highlighted={autoFilledFields.has('reasoningLevels')}
              onToggle={toggleLevel}
              onChangeDefault={(level) => {
                markTouched('reasoningLevels');
                patch({ defaultReasoningLevel: level });
              }}
            />
          ) : null}

          <div className="field">
            <span className="field-label">{copy.modelType}</span>
            <div
              className={autoFilledFields.has('modelType') ? 'mcfg-segmented is-autofilled' : 'mcfg-segmented'}
              role="radiogroup"
              aria-label={copy.modelType}
              data-autofilled={autoFilledFields.has('modelType') ? 'true' : undefined}
            >
              <label className={draft.modelType === 'chat' ? 'mcfg-seg-item is-active' : 'mcfg-seg-item'}>
                <input
                  type="radio"
                  className="mcfg-sr-only"
                  name="mcfg-model-type"
                  checked={draft.modelType === 'chat'}
                  onChange={() => changeModelType('chat')}
                />
                {copy.chatModel}
              </label>
              <label className={draft.modelType === 'embedding' ? 'mcfg-seg-item is-active' : 'mcfg-seg-item'}>
                <input
                  type="radio"
                  className="mcfg-sr-only"
                  name="mcfg-model-type"
                  checked={draft.modelType === 'embedding'}
                  onChange={() => changeModelType('embedding')}
                />
                {copy.embeddingModel}
              </label>
            </div>
          </div>

          <div className="field">
            <span className="field-label">{copy.status}</span>
            <div className="mcfg-toggle-grid">
              <Checkbox

                checked={draft.enabled}

                onChange={(event) => patch({ enabled: event.target.checked })}

              >

                {copy.enabled}

              </Checkbox>
              {hideDefaultToggle ? null : (
                <Checkbox

                  checked={draft.isDefault}

                  onChange={(event) => patch({ isDefault: event.target.checked })}

                >

                  {copy.setDefault}

                </Checkbox>
              )}
            </div>
          </div>

          {draft.modelType === 'chat' ? (
            <div className="field col-span-2">
              <span className="field-label">{copy.capabilities}</span>
              <div className="mcfg-cap-grid">
                <Checkbox

                  checked={draft.stream}

                  onChange={(event) => patch({ stream: event.target.checked })}

                >

                  {copy.stream}

                </Checkbox>
                <Checkbox
                  checked={draft.supportsTools}
                  className={autoFilledFields.has('supportsTools') ? 'is-autofilled' : undefined}
                  data-autofilled={autoFilledFields.has('supportsTools') ? 'true' : undefined}
                  onChange={(event) => {
                    markTouched('supportsTools');
                    patch({ supportsTools: event.target.checked });
                  }}
                >
                  {copy.supportsTools}
                </Checkbox>
                <Checkbox
                  checked={draft.supportsVision}
                  className={autoFilledFields.has('supportsVision') ? 'is-autofilled' : undefined}
                  data-autofilled={autoFilledFields.has('supportsVision') ? 'true' : undefined}
                  onChange={(event) => {
                    markTouched('supportsVision');
                    patch({ supportsVision: event.target.checked });
                  }}
                >
                  {copy.supportsVision}
                </Checkbox>
              </div>
            </div>
          ) : null}

          <ModelConfigAdvancedSection
            open={advancedOpen}
            onToggleOpen={setAdvancedOpen}
            draft={draft}
            allModels={allModels}
            editingId={editing?.id ?? null}
            invalidFieldId={invalidFieldId}
            autoFilledFields={autoFilledFields}
            onPatch={patchAdvanced}
          />
        </div>
      </form>
    </AppDialog>
  );
}
