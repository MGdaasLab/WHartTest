import type {
  AudioCaptureError,
  AudioCaptureResult,
  VoiceAutoStopReason,
  VoiceLevelMeta,
  VoiceRecorderOptions,
} from '../lib/audioCapture';

export interface AudioRecorderLike {
  start(options?: VoiceRecorderOptions): Promise<{ maxDurationMs: number }>;
  stop(): Promise<AudioCaptureResult>;
  cancel(): void;
}

export interface PluginAudioBridgeEvent {
  topic: 'host.audio.level' | 'host.audio.stopped' | 'host.audio.error';
  payload: Record<string, unknown>;
}

/**
 * Owns at most one active host microphone recorder per T2 iframe bridge session.
 * Every asynchronous callback and start completion verifies recorder ownership so a
 * replaced, cancelled, or revoked recorder can never push stale events to the plugin.
 */
export class PluginIframeAudioBridge {
  private activeRecorder: AudioRecorderLike | null = null;
  private readonly createRecorder: () => AudioRecorderLike;
  private readonly isBridgeActive: () => boolean;
  private readonly postEvent: (event: PluginAudioBridgeEvent) => void;

  constructor(deps: {
    createRecorder: () => AudioRecorderLike;
    isBridgeActive: () => boolean;
    postEvent: (event: PluginAudioBridgeEvent) => void;
  }) {
    this.createRecorder = deps.createRecorder;
    this.isBridgeActive = deps.isBridgeActive;
    this.postEvent = deps.postEvent;
  }

  async start(params: Record<string, unknown>): Promise<{ recording: true; maxDurationMs: number }> {
    if (this.activeRecorder) {
      const prev = this.activeRecorder;
      this.activeRecorder = null;
      prev.cancel();
    }

    const rawMaxMs =
      typeof params.maxDurationMs === 'number'
        ? params.maxDurationMs
        : typeof params.maxDurationSec === 'number'
          ? params.maxDurationSec * 1000
          : 60_000;
    const maxDurationMs = Math.max(1000, Math.min(60_000, Math.round(rawMaxMs)));

    const rawSilenceMs =
      typeof params.silenceMs === 'number'
        ? params.silenceMs
        : typeof params.silenceDurationMs === 'number'
          ? params.silenceDurationMs
          : 1500;
    const autoStopOnSilence = params.autoStopOnSilence === true;
    const silenceDurationMs = Math.max(600, Math.min(5000, Math.round(rawSilenceMs)));

    const recorder = this.createRecorder();
    this.activeRecorder = recorder;

    try {
      const started = await recorder.start({
        maxDurationMs,
        autoStopOnSilence,
        silenceDurationMs,
        onLevel: (level: number, durationMs: number, limitMs: number, meta?: VoiceLevelMeta) => {
          if (this.activeRecorder !== recorder) return;
          if (!this.isBridgeActive()) return;
          this.postEvent({
            topic: 'host.audio.level',
            payload: {
              level,
              durationMs,
              maxDurationMs: limitMs,
              ...(meta ?? {}),
            },
          });
        },
        onAutoStop: (result: AudioCaptureResult, reason: VoiceAutoStopReason) => {
          if (this.activeRecorder !== recorder) return;
          this.activeRecorder = null;
          if (!this.isBridgeActive()) return;
          this.postEvent({
            topic: 'host.audio.stopped',
            payload: { ...result, reason },
          });
        },
        onNoSpeech: () => {
          if (this.activeRecorder !== recorder) return;
          this.activeRecorder = null;
          if (!this.isBridgeActive()) return;
          this.postEvent({
            topic: 'host.audio.stopped',
            payload: { reason: 'no_speech' },
          });
        },
        onError: (err: AudioCaptureError) => {
          if (this.activeRecorder !== recorder) return;
          this.activeRecorder = null;
          if (!this.isBridgeActive()) return;
          this.postEvent({
            topic: 'host.audio.error',
            payload: { code: err.code, message: err.message },
          });
        },
      });

      if (!this.isBridgeActive() || this.activeRecorder !== recorder) {
        recorder.cancel();
        if (this.activeRecorder === recorder) {
          this.activeRecorder = null;
        }
        throw new Error('Audio recording was cancelled or superseded');
      }

      return { recording: true, maxDurationMs: started.maxDurationMs };
    } catch (err) {
      if (this.activeRecorder === recorder) {
        this.activeRecorder = null;
      }
      throw err;
    }
  }

  async stop(): Promise<AudioCaptureResult> {
    const recorder = this.activeRecorder;
    this.activeRecorder = null;
    if (!recorder) {
      throw new Error('No active audio recording');
    }
    return recorder.stop();
  }

  cancel(): { cancelled: true } {
    if (this.activeRecorder) {
      const recorder = this.activeRecorder;
      this.activeRecorder = null;
      recorder.cancel();
    }
    return { cancelled: true };
  }
}
