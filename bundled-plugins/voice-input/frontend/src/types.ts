/** Plugin-facing types for the voice-input T1 worker status contract. */

export type Language = 'zh' | 'en';

export type ComponentStatus = 'ready' | 'needs_setup' | 'disabled';
export type VoiceProvider = 'sensevoice' | 'openai';
export type DownloadState = 'idle' | 'downloading' | 'extracting' | 'ready' | 'error';
export type SetupState = 'idle' | 'initializing' | 'installing' | 'ready' | 'failed' | 'skipped';

export interface VoiceComponent {
  id: string;
  configKey: string;
  title: string;
  titleEn?: string;
  description: string;
  descriptionEn?: string;
  packageName: string;
  enabled: boolean;
  status: ComponentStatus;
}

export interface SenseVoiceDependency {
  installed?: boolean;
  version?: string;
  pythonExecutable?: string;
}

export interface SenseVoiceModel {
  ready?: boolean;
  source?: 'bundled' | 'managed' | '';
  sizeBytes?: number;
  modelDir?: string;
}

export interface SenseVoiceDownload {
  state?: DownloadState;
  percent?: number;
  message?: string;
  error?: string;
}

export interface SenseVoiceSettings {
  language?: string;
  numThreads?: number;
  downloadUrl?: string;
  customModelDir?: string;
  useItn?: boolean;
}

export interface SenseVoiceSection {
  dependency?: SenseVoiceDependency;
  model?: SenseVoiceModel;
  download?: SenseVoiceDownload;
  settings?: SenseVoiceSettings;
}

export interface OpenAiSection {
  baseUrl?: string;
  model?: string;
  language?: string;
  hasApiKey?: boolean;
  apiKeyMasked?: string;
}

export interface ComposerSection {
  autoStopOnSilence?: boolean;
  autoSend?: boolean;
  continuous?: boolean;
  silenceMs?: number;
  autoStripTags?: boolean;
}

export interface EndpointSection {
  path?: string;
  timeoutSeconds?: number;
}

export interface VoicePluginInfo {
  id?: string;
  name?: string;
  nameEn?: string;
  version?: string;
  badge?: string;
}

export interface VoiceStatus {
  ok?: boolean;
  plugin?: VoicePluginInfo;
  enabled?: boolean;
  composerEnabled?: boolean;
  activeProvider?: VoiceProvider;
  providerReady?: boolean;
  components?: VoiceComponent[];
  sensevoice?: SenseVoiceSection;
  openai?: OpenAiSection;
  composer?: ComposerSection;
  endpoint?: EndpointSection;
}

/** `host.plugin.setup` snapshot (states localized by the host before delivery). */
export interface HostSetupStatus {
  pluginId?: string;
  state?: SetupState;
  message?: string;
  error?: string;
  reason?: string;
  reasonDetail?: string;
  hint?: string;
  packages?: string[];
  missing?: string[];
}

export interface TranscribeResult {
  ok?: boolean;
  text?: string;
  provider?: VoiceProvider | string;
  detectedLanguage?: string;
  elapsedMs?: number;
  needsSetup?: boolean;
  message?: string;
  code?: string;
}

export interface AudioPayload {
  audioBase64?: string;
  durationMs?: number;
  level?: number;
  reason?: string;
  message?: string;
}