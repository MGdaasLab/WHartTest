import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Switch, Tag } from 'antd';
import { copyToClipboard, errMsg, transcribeAudio } from '../../api';
import { getCopy } from '../../i18n';
import { decodeAudioFileToWavBase64 } from '../../audio';
import type { HostCtx } from '../../hooks/useHost';
import type {
  AudioPayload,
  ComposerSection,
  EndpointSection,
  HostSetupStatus,
  OpenAiSection,
  SenseVoiceSection,
  TranscribeResult,
  VoiceComponent,
  VoiceProvider,
  VoiceStatus,
} from '../../types';
import { ComponentsList } from './components/ComponentsList';
import { RecordStage } from './components/RecordStage';
import { SetupCard } from './components/SetupCard';
import { ApiEndpointPanel, ComposerPanel, ProviderPanel, SenseVoicePanel } from './components/panels';
import { useRecorder } from './useRecorder';
import { useVoiceStatus } from './useVoiceStatus';

const RECORD_MAX_DURATION_SEC = 60;
const EMPTY_SENSEVOICE: SenseVoiceSection = {};
const EMPTY_OPENAI: OpenAiSection = {};
const EMPTY_COMPOSER: ComposerSection = {};
const EMPTY_ENDPOINT: EndpointSection = {};
/** Map audio-pipeline error codes onto bilingual copy; unknown errors keep their message. */
function audioErrorCopy(e: unknown, t: ReturnType<typeof getCopy>): string {
  const code = e && typeof e === 'object' && 'code' in e ? String((e as { code: unknown }).code) : '';
  if (code === 'audio_context_unavailable') return t.audioContextUnavailable;
  if (code === 'audio_decode_failed') return t.audioDecodeFailed;
  if (code === 'audio_read_failed') return t.audioReadFailed;
  return errMsg(e) || t.audioDecodeFailed;
}

/** The whole plugin page: header, setup banner, try-it stage, component settings. */
export function VoiceInputPage({ host }: { host: HostCtx }) {
  const { lang, t } = host;
  const {
    status, setup, banner, setBanner, refreshStatus, saveConfigPatch,
    handleRetrySetup, handleDownloadModel, handleDeleteModel, handleTestProvider,
    setupActive, setCompletionMessage,
  } = useVoiceStatus();

  const [expandedComp, setExpandedComp] = useState<string | null>(null);
  const [transcript, setTranscript] = useState('');
  const [transcriptMeta, setTranscriptMeta] = useState('');
  const [hasTranscript, setHasTranscript] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [heroStatus, setHeroStatus] = useState<{ text: string; error: boolean }>({ text: '', error: false });
  const testBusyRef = useRef(false);
  const [testBusy, setTestBusy] = useState(false);

  // Completed auto-setup banner text follows the language.
  useEffect(() => {
    setCompletionMessage(t.autoSetupCompletedBanner);
  }, [t.autoSetupCompletedBanner, setCompletionMessage]);

  useEffect(() => {
    void refreshStatus();
    // Initial load only; later reloads happen through explicit actions / the poll.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const composerCfg = status?.composer || EMPTY_COMPOSER;
  const autoStopOnSilence = composerCfg.autoStopOnSilence !== false;
  const silenceMs = Number(composerCfg.silenceMs || 1500);

  const transcribeWavBase64 = useCallback(
    async (audioBase64: string, durationMs: number) => {
      setTranscribing(true);
      setHeroStatus({ text: t.transcribing, error: false });
      try {
        const res = (await transcribeAudio({ audioBase64, durationMs, language: lang })) as TranscribeResult;
        // bridge.invoke already throws on ok:false, so this is the success path.
        const text = String(res.text || '').trim();
        if (!text) {
          setHeroStatus({ text: t.emptyAudioErr, error: false });
          return;
        }
        setHeroStatus({ text: '', error: false });
        setTranscript(text);
        setHasTranscript(true);
        const parts = [res.provider === 'openai' ? t.providerLabelOpenai : t.providerLabelSensevoice];
        if (res.detectedLanguage) parts.push(res.detectedLanguage);
        if (typeof res.elapsedMs === 'number') parts.push(`${res.elapsedMs}ms`);
        setTranscriptMeta(parts.join(' · '));
      } catch (e) {
        setHeroStatus({ text: errMsg(e) || t.transcribeFailed, error: true });
        // Worker rejections (ok:false) carry needsSetup in the bridge error details.
        const details = (e as { details?: TranscribeResult }).details;
        if (details?.needsSetup && status?.activeProvider === 'sensevoice') {
          setExpandedComp('speech-to-text-sensevoice');
        }
      } finally {
        setTranscribing(false);
      }
    },
    [lang, status?.activeProvider, t.emptyAudioErr, t.providerLabelOpenai, t.providerLabelSensevoice, t.transcribeFailed, t.transcribing],
  );

  const handleAudioStopped = useCallback(
    (payload: AudioPayload) => {
      if (payload.audioBase64) {
        void transcribeWavBase64(payload.audioBase64, Number(payload.durationMs || 0));
      } else if (payload.reason === 'no_speech') {
        setHeroStatus({ text: t.noSpeechStopped, error: false });
      }
    },
    [t.noSpeechStopped, transcribeWavBase64],
  );

  const { recording, level, durationMs, start, stop, cancel } = useRecorder({
    autoStopOnSilence,
    silenceMs,
    maxDurationSec: RECORD_MAX_DURATION_SEC,
    onStopped: handleAudioStopped,
    onError: (message) => setHeroStatus({ text: message || t.micError, error: true }),
  });

  const handleToggleRecord = useCallback(async () => {
    if (transcribing) return;
    if (!recording) {
      setHeroStatus({ text: autoStopOnSilence ? t.recordingAutoStopHint : t.recordingActive, error: false });
      try {
        await start();
      } catch (e) {
        setHeroStatus({ text: errMsg(e) || t.recordStartFailed, error: true });
      }
      return;
    }
    try {
      const audio = await stop();
      if (audio.audioBase64) await transcribeWavBase64(audio.audioBase64, Number(audio.durationMs || 0));
      else setHeroStatus({ text: t.emptyAudioErr, error: false });
    } catch (e) {
      setHeroStatus({ text: errMsg(e) || t.emptyAudioErr, error: true });
    }
  }, [autoStopOnSilence, recording, start, stop, t.emptyAudioErr, t.recordingActive, t.recordingAutoStopHint, t.recordStartFailed, transcribeWavBase64, transcribing]);

  const handleCancelRecord = useCallback(() => {
    setHeroStatus({ text: '', error: false });
    void cancel();
  }, [cancel]);

  const handleUploadFile = useCallback(
    async (file: File) => {
      setHeroStatus({ text: t.decodingFile, error: false });
      try {
        const wav = await decodeAudioFileToWavBase64(file);
        await transcribeWavBase64(wav.audioBase64, wav.durationMs);
      } catch (e) {
        setHeroStatus({ text: audioErrorCopy(e, t), error: true });
      }
    },
    [t.audioDecodeFailed, t.decodingFile, transcribeWavBase64],
  );

  const handleCopyTranscript = useCallback(async () => {
    const ok = await copyToClipboard(transcript);
    if (ok) setBanner(t.copied, 'success');
  }, [setBanner, t.copied, transcript]);

  const runProviderTest = useCallback(
    async (provider: VoiceProvider) => {
      if (testBusyRef.current) return;
      testBusyRef.current = true;
      setTestBusy(true);
      try {
        await handleTestProvider(provider);
      } finally {
        testBusyRef.current = false;
        setTestBusy(false);
      }
    },
    [handleTestProvider],
  );

  const handleCopyPackage = useCallback(async () => {
    const ok = await copyToClipboard('sherpa-onnx');
    setBanner(ok ? t.copyPkgDone : 'sherpa-onnx', ok ? 'success' : 'info');
  }, [setBanner, t.copyPkgDone]);

  const renderPanel = useCallback(
    (comp: VoiceComponent) => {
      const sv = status?.sensevoice || EMPTY_SENSEVOICE;
      const openai = status?.openai || EMPTY_OPENAI;
      const endpoint = status?.endpoint || EMPTY_ENDPOINT;
      const composer = status?.composer || EMPTY_COMPOSER;
      const activeProvider: VoiceProvider = status?.activeProvider === 'openai' ? 'openai' : 'sensevoice';
      if (comp.id === 'speech-to-text') {
        return (
          <ProviderPanel
            key="panel-stt"
            t={t}
            activeProvider={activeProvider}
            openai={openai}
            busy={testBusy}
            onTest={runProviderTest}
            onSelectProvider={(provider) => void saveConfigPatch({ activeProvider: provider }, t.savedOk)}
            onSaveOpenAi={({ baseUrl, model, language, apiKey }) =>
              void saveConfigPatch(
                { openai: { baseUrl, model, language, ...(apiKey ? { apiKey } : {}) } },
                t.savedOk,
              )
            }
            onClearApiKey={() => void saveConfigPatch({ openai: { clearApiKey: true } }, t.savedOk)}
          />
        );
      }
      if (comp.id === 'speech-to-text-sensevoice') {
        return (
          <SenseVoicePanel
            key="panel-sv"
            t={t}
            sensevoice={sv}
            busy={testBusy}
            onTest={runProviderTest}
            onSaveSettings={(values) => void saveConfigPatch({ sensevoice: values }, t.savedOk)}
            onToggleItn={(next) => void saveConfigPatch({ sensevoice: { useItn: next } })}
            onCopyPackage={() => void handleCopyPackage()}
            onDownloadModel={(customUrl) => void handleDownloadModel(customUrl)}
            onDeleteModel={() => void handleDeleteModel()}
          />
        );
      }
      if (comp.id === 'api-speech-to-text') {
        return (
          <ApiEndpointPanel
            key="panel-api"
            t={t}
            endpointPath={endpoint.path || ''}
            timeoutSeconds={Number(endpoint.timeoutSeconds || 90)}
            activeProvider={activeProvider}
            busy={testBusy}
            onTest={runProviderTest}
          />
        );
      }
      return (
        <ComposerPanel
          key="panel-composer"
          t={t}
          composer={composer}
          onToggle={(key, next) => void saveConfigPatch({ composer: { [key]: next } })}
          onSilenceChange={(ms) => void saveConfigPatch({ composer: { silenceMs: ms } }, t.savedOk)}
        />
      );
    },
    [handleCopyPackage, handleDeleteModel, handleDownloadModel, handleTestProvider, saveConfigPatch, status, t, testBusy],
  );

  const enabledCount = useMemo(
    () => (status?.components || []).filter((c) => status?.enabled && c.enabled).length,
    [status],
  );

  if (!status) {
    // First render waits for the worker status; errors surface through the banner.
    return (
      <main className="vi-page">
        <h1 className="vi-title">{t.pageTitle}</h1>
        {banner ? <div className={`vi-banner vi-banner--${banner.tone}`} role="status">{banner.text}</div> : null}
      </main>
    );
  }

  const plugin = status.plugin || {};
  const setupPhase = setupPhaseOf(setupActive, status, setup);

  return (
    <main className="vi-page">
      <h1 className="vi-title">{t.pageTitle}</h1>
      {banner ? (
        <div className={`vi-banner vi-banner--${banner.tone}`} role="status" aria-live="polite" data-testid="banner">
          {banner.text}
        </div>
      ) : null}

      <header className="vi-header">
        <div className="vi-header-left">
          <div className="vi-app-icon" aria-hidden="true">🎤</div>
          <div className="vi-title-block">
            <div className="vi-title-row">
              <Tag className="vi-pill">{`v${plugin.version || '0.1.0'}`}</Tag>
              <Tag color="gold" className="vi-pill">{t.badge}</Tag>
            </div>
            <div className="vi-pkg-id">{plugin.id || 'com.wharttest.voice-input'}</div>
            <p className="vi-subtitle">{t.subtitle}</p>
          </div>
        </div>
        <div className="vi-header-actions">
          <Switch
            checked={status.enabled === true}
            onChange={(next) => void saveConfigPatch({ enabled: next })}
            aria-label={t.masterSwitchAria}
            data-testid="master-switch"
          />
        </div>
      </header>

      {setupPhase ? (
        <SetupCard status={status} setup={setup} phase={setupPhase} t={t} onRetry={() => void handleRetrySetup()} />
      ) : null}

      <RecordStage
        t={t}
        recording={recording}
        transcribing={transcribing}
        level={level}
        durationMs={durationMs}
        transcript={transcript}
        transcriptMeta={transcriptMeta}
        hasTranscript={hasTranscript}
        statusLine={heroStatus.text}
        statusError={heroStatus.error}
        onToggleRecord={() => void handleToggleRecord()}
        onCancel={handleCancelRecord}
        onUploadFile={(file) => void handleUploadFile(file)}
        onTranscriptChange={setTranscript}
        onCopy={() => void handleCopyTranscript()}
      />

      <ComponentsList
        lang={lang}
        t={t}
        components={status.components || []}
        enabledCount={enabledCount}
        expandedComp={expandedComp}
        busy={testBusy}
        renderPanel={renderPanel}
        onToggleExpand={(compId) => setExpandedComp((cur) => (cur === compId ? null : compId))}
        onToggleComponent={(configKey, enabled) => void saveConfigPatch({ components: { [configKey]: enabled } })}
      />
    </main>
  );
}


/** Derive which auto-setup card phase should render (null = hidden). */
function setupPhaseOf(
  setupActive: boolean,
  status: VoiceStatus,
  setup: HostSetupStatus | null,
): 'installing' | 'downloading' | 'failed' | null {
  if (!setupActive) return null;
  const setupState = setup?.state || 'idle';
  const dl = status.sensevoice?.download || {};
  if (setupState === 'installing') return 'installing';
  if (dl.state === 'downloading' || dl.state === 'extracting' || setupState === 'initializing') return 'downloading';
  return 'failed';
}