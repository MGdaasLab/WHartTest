import { useEffect } from 'react';
import { Button, Form, Input, Select, Switch } from 'antd';
import { AppForm, AppFormItem } from '../../../components';
import type { Copy } from '../../../i18n';
import type { ComposerSection, OpenAiSection, SenseVoiceSection, VoiceProvider } from '../../../types';

interface ProviderPanelProps {
  t: Copy;
  onTest: (provider: VoiceProvider) => void;
  busy?: boolean;
  activeProvider: VoiceProvider;
  openai: OpenAiSection;
  onSelectProvider: (provider: VoiceProvider) => void;
  onSaveOpenAi: (values: { baseUrl: string; model: string; language: string; apiKey: string }) => void;
  onClearApiKey: () => void;
}

interface OpenAiFormValues {
  baseUrl: string;
  model: string;
  language: string;
  apiKey: string;
}

/** `speech-to-text`: engine selection + OpenAI-compatible remote STT form. */
export function ProviderPanel({
  t, activeProvider, openai, onSelectProvider, onSaveOpenAi, onClearApiKey, onTest, busy,
}: ProviderPanelProps) {
  const [form] = Form.useForm<OpenAiFormValues>();

  // Re-seed local edits when the saved settings change behind the panel.
  useEffect(() => {
    form.resetFields();
    form.setFieldsValue({
      baseUrl: openai.baseUrl || '',
      model: openai.model || '',
      language: openai.language || '',
      apiKey: '',
    });
  }, [form, openai]);

  const providers: { key: VoiceProvider; title: string; desc: string }[] = [
    { key: 'sensevoice', title: t.providerSensevoice, desc: t.providerSensevoiceDesc },
    { key: 'openai', title: t.providerOpenai, desc: t.providerOpenaiDesc },
  ];

  const submit = (values: OpenAiFormValues) => {
    onSaveOpenAi({
      baseUrl: values.baseUrl.trim(),
      model: values.model.trim(),
      language: values.language.trim(),
      apiKey: values.apiKey.trim(),
    });
  };

  return (
    <div className="vi-comp-panel" data-testid="panel-speech-to-text">
      <div className="vi-provider-tabs">
        {providers.map((p) => (
          <button
            key={p.key}
            type="button"
            className={`vi-provider-card${activeProvider === p.key ? ' is-active' : ''}`}
            aria-pressed={activeProvider === p.key ? 'true' : 'false'}
            onClick={() => onSelectProvider(p.key)}
            data-testid={`provider-card-${p.key}`}
          >
            <span className="vi-provider-card-title">{p.title}</span>
            <span className="vi-provider-card-sub">{p.desc}</span>
          </button>
        ))}
      </div>
      <AppForm form={form} className="vi-form-grid" onFinish={submit}>
        <AppFormItem className="vi-field" name="baseUrl" label={t.oaBaseUrlLabel}>
          <Input id="vi-oa-base-url" type="url" />
        </AppFormItem>
        <AppFormItem className="vi-field" name="model" label={t.oaModelLabel}>
          <Input id="vi-oa-model" />
        </AppFormItem>
        <AppFormItem className="vi-field" name="language" label={t.oaLangLabel}>
          <Input id="vi-oa-language" placeholder="zh / en / auto" />
        </AppFormItem>
        <AppFormItem
          className="vi-field"
          name="apiKey"
          label={t.oaKeyLabel}
          extra={openai.hasApiKey ? (
            <div className="vi-inline-note" data-testid="oa-key-note">{t.oaKeySaved(openai.apiKeyMasked || '***')}</div>
          ) : undefined}
        >
          <Input.Password
            id="vi-oa-api-key"
            autoComplete="new-password"
            placeholder={openai.hasApiKey ? '••••••••' : 'sk-...'}
          />
        </AppFormItem>
      </AppForm>
      <div className="vi-row-actions">
        <Button type="primary" onClick={() => form.submit()} data-testid="panel-save">{t.saveBtn}</Button>
        <Button onClick={() => onTest(activeProvider)} disabled={busy}>{t.testBtn}</Button>
        {openai.hasApiKey ? (
          <Button danger onClick={onClearApiKey} data-testid="btn-clear-oa-key">{t.oaKeyClear}</Button>
        ) : null}
      </div>
    </div>
  );
}

export const SV_LANGUAGE_OPTIONS = ['auto', 'zh', 'en', 'ja', 'ko', 'yue'] as const;

interface SenseVoicePanelProps {
  t: Copy;
  onTest: (provider: VoiceProvider) => void;
  busy?: boolean;
  sensevoice: SenseVoiceSection;
  onSaveSettings: (values: {
    language: string;
    numThreads: number;
    downloadUrl: string;
    customModelDir: string;
  }) => void;
  onToggleItn: (next: boolean) => void;
  onCopyPackage: () => void;
  onDownloadModel: (customUrl: string) => void;
  onDeleteModel: () => void;
}

interface SenseVoiceFormValues {
  language: string;
  numThreads: string;
  downloadUrl: string;
  customModelDir: string;
}

/** `speech-to-text-sensevoice`: dependency / model checklist + local ASR settings. */
export function SenseVoicePanel({
  t, sensevoice, onSaveSettings, onToggleItn, onCopyPackage, onDownloadModel, onDeleteModel, onTest, busy,
}: SenseVoicePanelProps) {
  const [form] = Form.useForm<SenseVoiceFormValues>();
  const dep = sensevoice.dependency || {};
  const model = sensevoice.model || {};
  const dl = sensevoice.download || {};
  const settings = sensevoice.settings || {};

  useEffect(() => {
    form.resetFields();
    form.setFieldsValue({
      language: settings.language || 'auto',
      numThreads: String(settings.numThreads ?? 2),
      downloadUrl: settings.downloadUrl || '',
      customModelDir: settings.customModelDir || '',
    });
  }, [form, settings]);

  const dlBusy = dl.state === 'downloading' || dl.state === 'extracting';
  const sizeMb = model.sizeBytes ? Math.max(1, Math.round(model.sizeBytes / (1024 * 1024))) : 0;
  const modelPill = model.ready
    ? model.source === 'bundled'
      ? t.modelBundledBadge(sizeMb)
      : t.modelReady(sizeMb)
    : t.modelMissing;
  const itn = settings.useItn !== false;

  const submit = (values: SenseVoiceFormValues) => {
    onSaveSettings({
      language: values.language,
      numThreads: Math.max(1, Math.min(16, Number(values.numThreads) || 2)),
      downloadUrl: values.downloadUrl.trim(),
      customModelDir: values.customModelDir.trim(),
    });
  };

  return (
    <div className="vi-comp-panel" data-testid="panel-sensevoice">
      <div className="vi-checklist-row">
        <div className="vi-checklist-info">
          <div className="vi-checklist-title">
            <span>{t.depTitle}</span>
            <span className={`vi-pill${dep.installed ? ' vi-pill--ok' : ' vi-pill--warn'}`} data-testid="dep-pill">
              {dep.installed ? t.depReady(dep.version) : t.depMissing}
            </span>
          </div>
          <div className="vi-checklist-sub">{dep.installed ? dep.pythonExecutable || '' : t.depHint}</div>
        </div>
        <Button onClick={onCopyPackage} data-testid="btn-copy-pkg">{t.copyPkgBtn}</Button>
      </div>

      <div className="vi-checklist-row">
        <div className="vi-checklist-info">
          <div className="vi-checklist-title">
            <span>{t.modelTitle}</span>
            <span className={`vi-pill${model.ready ? ' vi-pill--ok' : ' vi-pill--warn'}`} data-testid="model-pill">
              {modelPill}
            </span>
          </div>
          <div className="vi-checklist-sub" data-testid="model-dir">{model.modelDir || ''}</div>
        </div>
        <div className="vi-row-actions">
          {model.source !== 'bundled' ? (
            <Button
              type="primary"
              onClick={() => onDownloadModel(String(form.getFieldValue('downloadUrl') || '').trim())}
              disabled={dlBusy}
              data-testid="btn-model-download"
            >
              {model.ready ? t.modelRedownloadBtn : t.modelDownloadBtn}
            </Button>
          ) : null}
          {model.ready && model.source === 'managed' ? (
            <Button danger onClick={onDeleteModel} data-testid="btn-model-delete">{t.modelDeleteBtn}</Button>
          ) : null}
        </div>
      </div>

      {dlBusy || dl.state === 'error' ? (
        <div className="vi-progress-wrap" data-testid="dl-progress">
          <div className="vi-inline-note">{dl.error || dl.message || ''}</div>
          <Progress value={Number(dl.percent || 0)} />
        </div>
      ) : null}

      <AppForm form={form} className="vi-form-grid" onFinish={submit}>
        <AppFormItem className="vi-field" name="language" label={t.svLangLabel}>
          <Select
            id="vi-sv-language"
            options={SV_LANGUAGE_OPTIONS.map((code) => ({ value: code, label: code }))}
            data-testid="sv-language"
          />
        </AppFormItem>
        <AppFormItem className="vi-field" name="numThreads" label={t.svThreadsLabel}>
          <Input id="vi-sv-threads" type="number" min={1} max={16} />
        </AppFormItem>
        <AppFormItem className="vi-field vi-field--full" name="downloadUrl" label={t.modelUrlLabel}>
          <Input id="vi-sv-download-url" type="url" />
        </AppFormItem>
        <AppFormItem
          className="vi-field vi-field--full"
          name="customModelDir"
          label={t.modelDirLabel}
        >
          <Input id="vi-sv-custom-dir" placeholder="models/sensevoice-int8" />
        </AppFormItem>
      </AppForm>

      <div className="vi-inline-switch">
        <span className="vi-inline-note">{t.svItnLabel}</span>
        <Switch checked={itn} onChange={onToggleItn} aria-label={t.svItnLabel} data-testid="sv-itn-switch" />
      </div>

      <div className="vi-row-actions">
        <Button type="primary" onClick={() => form.submit()} data-testid="panel-save">{t.saveBtn}</Button>
        <Button onClick={() => onTest('sensevoice')} disabled={busy}>{t.testBtn}</Button>
      </div>
    </div>
  );
}

function Progress({ value }: { value: number }) {
  return (
    <div className="vi-progress-track">
      <div className="vi-progress-fill" style={{ width: `${Math.max(0, Math.min(100, value))}%` }} />
    </div>
  );
}

interface ApiEndpointPanelProps {
  t: Copy;
  endpointPath: string;
  timeoutSeconds: number;
  activeProvider: VoiceProvider;
  onTest: (provider: VoiceProvider) => void;
  busy?: boolean;
}

/** `api-speech-to-text`: read-only endpoint facts + readiness check. */
export function ApiEndpointPanel({
  t, endpointPath, timeoutSeconds, activeProvider, onTest, busy,
}: ApiEndpointPanelProps) {
  return (
    <div className="vi-comp-panel" data-testid="panel-api-speech-to-text">
      <div className="vi-form-grid">
        <div className="vi-field">
          <label>{t.apiEndpointLabel}</label>
          <div className="vi-pkg-id" data-testid="api-endpoint">{endpointPath}</div>
        </div>
        <div className="vi-field">
          <label>{t.apiTimeoutLabel}</label>
          <div className="vi-pkg-id" data-testid="api-timeout">{timeoutSeconds}s</div>
        </div>
      </div>
      <div className="vi-row-actions">
        <Button onClick={() => onTest(activeProvider)} disabled={busy}>{t.testBtn}</Button>
      </div>
    </div>
  );
}

export const SILENCE_CHOICES = [1000, 1500, 2000, 3000] as const;

interface ComposerPanelProps {
  t: Copy;
  composer: ComposerSection;
  onToggle: (key: 'autoStopOnSilence' | 'autoSend' | 'continuous' | 'autoStripTags', next: boolean) => void;
  onSilenceChange: (ms: number) => void;
}

/** `chat-voice-input`: composer microphone behaviour switches. */
export function ComposerPanel({ t, composer, onToggle, onSilenceChange }: ComposerPanelProps) {
  const silenceMs = Number(composer.silenceMs || 1500);
  const switches: { key: 'autoStopOnSilence' | 'autoSend' | 'continuous' | 'autoStripTags'; label: string; checked: boolean }[] = [
    { key: 'autoStopOnSilence', label: t.composerAutoStop, checked: composer.autoStopOnSilence !== false },
    { key: 'autoSend', label: t.composerAutoSend, checked: composer.autoSend === true },
    { key: 'continuous', label: t.composerContinuous, checked: composer.continuous === true },
    { key: 'autoStripTags', label: t.composerStripTags, checked: composer.autoStripTags !== false },
  ];
  return (
    <div className="vi-comp-panel" data-testid="panel-chat-voice-input">
      <div className="vi-inline-note">{t.composerHint}</div>
      {switches.map((item) => (
        <div className="vi-inline-switch" key={item.key}>
          <span className="vi-inline-note">{item.label}</span>
          <Switch
            checked={item.checked}
            onChange={(next) => onToggle(item.key, next)}
            aria-label={item.label}
            data-testid={`composer-switch-${item.key}`}
          />
        </div>
      ))}
      <div className="vi-form-grid">
        <div className="vi-field">
          <label htmlFor="vi-composer-silence">{t.composerSilenceMs}</label>
          <Select
            id="vi-composer-silence"
            value={silenceMs}
            onChange={onSilenceChange}
            options={SILENCE_CHOICES.map((ms) => ({ value: ms, label: t.silenceOptionLabel(ms) }))}
            data-testid="composer-silence"
          />
        </div>
      </div>
    </div>
  );
}
