import { vi } from 'vitest';
import type { AudioPayload, HostSetupStatus, VoiceStatus } from '../types';

export type RpcHandler = (method: string, params: Record<string, unknown>) => unknown | Promise<unknown>;

export interface BridgeMockOptions {
  context?: Record<string, unknown>;
  rpcHandler?: RpcHandler;
}

/**
 * Deterministic window.PLUGIN_BRIDGE stand-in: resolves handlers immediately,
 * records every rpc/invoke call, and exposes the listener registries so tests
 * can push theme / context / host.audio events like the real host does.
 */
export class BridgeMock {
  rpcCalls: { method: string; params: Record<string, unknown> }[] = [];
  invokeCalls: { action: string; method: string; payload: Record<string, unknown> }[] = [];
  private themeListeners = new Set<(s: { dark: boolean; tokens: Record<string, string> | null }) => void>();
  private contextListeners = new Set<(ctx: Record<string, unknown>) => void>();
  private audioListeners = new Set<(e: { topic: string; payload: AudioPayload }) => void>();
  private rpcHandler: RpcHandler;
  private contextValue: Record<string, unknown>;

  startHandshake = vi.fn();
  reportHeight = vi.fn();

  constructor(opts: BridgeMockOptions = {}) {
    this.contextValue = opts.context || { mode: 'light', language: 'zh' };
    this.rpcHandler = opts.rpcHandler || (() => ({}));
  }

  async rpc<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
    this.rpcCalls.push({ method, params });
    return (await this.rpcHandler(method, params)) as T;
  }

  async invoke<T>(action: string, method: string = 'POST', payload: Record<string, unknown> = {}): Promise<T> {
    this.invokeCalls.push({ action, method, payload });
    const res = await this.rpcHandler(`invoke:${action}`, payload);
    if (res && typeof res === 'object' && (res as { ok?: boolean }).ok === false) {
      const err = new Error(String((res as { message?: string }).message || 'request failed')) as Error & { code?: string; details?: unknown };
      err.code = String((res as { code?: string }).code || 'plugin_error');
      err.details = res;
      throw err;
    }
    return res as T;
  }

  onTheme(fn: (s: { dark: boolean; tokens: Record<string, string> | null }) => void) {
    this.themeListeners.add(fn);
    return () => this.themeListeners.delete(fn);
  }

  onContextChanged(fn: (ctx: Record<string, unknown>) => void) {
    this.contextListeners.add(fn);
    return () => this.contextListeners.delete(fn);
  }

  onAudioEvent(fn: (e: { topic: string; payload: AudioPayload }) => void) {
    this.audioListeners.add(fn);
    return () => this.audioListeners.delete(fn);
  }

  getContext() {
    return this.contextValue;
  }

  pushTheme(dark: boolean, tokens: Record<string, string> | null = null) {
    // Mirror the real bridge client: the theme message also flips the document theme.
    document.documentElement.dataset.theme = dark ? 'dark' : 'light';
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
    for (const fn of this.themeListeners) fn({ dark, tokens });
  }

  pushContext(patch: Record<string, unknown>) {
    this.contextValue = { ...this.contextValue, ...patch };
    for (const fn of this.contextListeners) fn(this.contextValue);
  }

  pushAudio(topic: string, payload: AudioPayload = {}) {
    for (const fn of this.audioListeners) fn({ topic, payload });
  }
}

export function installBridge(mock: BridgeMock): BridgeMock {
  (window as unknown as { PLUGIN_BRIDGE?: unknown }).PLUGIN_BRIDGE = mock;
  return mock;
}

export interface StatusOverrides {
  status?: Partial<VoiceStatus>;
  setup?: Partial<HostSetupStatus>;
}

export function sampleStatus(overrides: Partial<VoiceStatus> = {}): VoiceStatus {
  return {
    ok: true,
    plugin: { id: 'com.wharttest.voice-input', name: '语音输入', nameEn: 'Voice Input', version: '0.1.0', badge: 'experimental' },
    enabled: true,
    composerEnabled: true,
    activeProvider: 'sensevoice',
    providerReady: true,
    components: [
      {
        id: 'speech-to-text',
        configKey: 'speechToText',
        title: '语音识别',
        titleEn: 'Speech Recognition',
        description: '管理语音识别服务，并选择识别服务。',
        descriptionEn: 'Manage speech-to-text providers and select the active backend.',
        packageName: '@wharttest/voice-speech-to-text',
        enabled: true,
        status: 'ready',
      },
      {
        id: 'speech-to-text-sensevoice',
        configKey: 'sensevoice',
        title: 'SenseVoice 本地识别',
        titleEn: 'SenseVoice Local ASR',
        description: '使用本机 SenseVoice 将录音转写为文字。',
        descriptionEn: 'Transcribe recordings locally using SenseVoice ONNX.',
        packageName: '@wharttest/voice-sensevoice-local',
        enabled: true,
        status: 'ready',
      },
      {
        id: 'api-speech-to-text',
        configKey: 'apiSpeechToText',
        title: '语音转写接口',
        titleEn: 'Speech-to-Text API',
        description: '为浏览器提供录音转写接口。',
        descriptionEn: 'Expose the browser-facing audio transcription endpoint.',
        packageName: '@wharttest/voice-api-speech-to-text',
        enabled: true,
        status: 'ready',
      },
      {
        id: 'chat-voice-input',
        configKey: 'chatVoiceInput',
        title: '录音输入',
        titleEn: 'Composer Voice Input',
        description: '录制语音并转写为文字填入输入框，可按需开启自动发送与持续对话。',
        descriptionEn: 'Record speech and transcribe into the composer (optional auto-send & continuous mode).',
        packageName: '@wharttest/voice-chat-composer',
        enabled: true,
        status: 'ready',
      },
    ],
    sensevoice: {
      dependency: { installed: true, version: '1.10.42', pythonExecutable: '/venv/bin/python' },
      model: { ready: true, source: 'managed', sizeBytes: 162529280, modelDir: 'plugin-data/voice/models' },
      download: { state: 'idle', percent: 0 },
      settings: { language: 'auto', numThreads: 2, downloadUrl: '', customModelDir: '', useItn: true },
    },
    openai: { baseUrl: 'https://api.openai.com/v1', model: 'whisper-1', language: '', hasApiKey: true, apiKeyMasked: 'sk-***abcd' },
    composer: { autoStopOnSilence: true, autoSend: false, continuous: false, silenceMs: 1500, autoStripTags: true },
    endpoint: { path: '/api/v1/x/com.wharttest.voice-input/transcribe', timeoutSeconds: 90 },
    ...overrides,
  };
}

export function sampleSetup(overrides: Partial<HostSetupStatus> = {}): HostSetupStatus {
  return { pluginId: 'com.wharttest.voice-input', state: 'ready', packages: [], missing: [], ...overrides };
}

/** Default rpc/invoke routing for the page tests; tests may override per case. */
export function makeStatusHandler(status: VoiceStatus, setup: HostSetupStatus): RpcHandler {
  return (method, params) => {
    if (method === 'host.context') return { mode: 'light', language: 'zh' };
    if (method === 'host.plugin.setup') return setup;
    if (method === 'host.plugin.retrySetup') return { setup };
    if (method === 'invoke:status') return status;
    if (method === 'invoke:model/status') return {
      ok: true,
      dependency: status.sensevoice?.dependency,
      model: status.sensevoice?.model,
      download: status.sensevoice?.download,
    };
    if (method === 'invoke:config/update') {
      // The worker merges section patches into the stored config and returns the rebuilt
      // status. `components` is stored as a configKey->bool map but is REPORTED as an array
      // (build_status), so a `components` patch flips enabled flags by configKey instead of
      // being shallow-merged into the array (which used to expand it into an object and
      // crash the page render with a components.filter-is-not-a-function TypeError).
      const merged: Record<string, unknown> = { ...status };
      for (const [key, value] of Object.entries(params)) {
        const base = merged[key];
        if (key === 'components' && value && typeof value === 'object' && !Array.isArray(value) && Array.isArray(base)) {
          const patch = value as Record<string, unknown>;
          merged[key] = (base as NonNullable<VoiceStatus['components']>).map((comp) =>
            Object.prototype.hasOwnProperty.call(patch, comp.configKey)
              ? { ...comp, enabled: Boolean(patch[comp.configKey]) }
              : comp,
          );
          continue;
        }
        if (
          value &&
          typeof value === 'object' &&
          !Array.isArray(value) &&
          base &&
          typeof base === 'object' &&
          !Array.isArray(base)
        ) {
          merged[key] = { ...(base as Record<string, unknown>), ...(value as Record<string, unknown>) };
        } else {
          merged[key] = value;
        }
      }
      return merged as VoiceStatus;
    }
    if (method === 'invoke:transcribe') return {
      ok: true,
      text: '会议纪要：确认发布窗口。',
      provider: 'sensevoice',
      detectedLanguage: 'zh',
      elapsedMs: 123,
    };
    if (method === 'invoke:provider/test') return { ok: true, provider: 'sensevoice', message: 'SenseVoice 本地识别环境与模型就绪' };
    if (method === 'invoke:model/download') return { ok: true, job: { state: 'downloading', percent: 0 } };
    if (method === 'invoke:model/delete') return { ok: true, removed: true };
    return {};
  };
}