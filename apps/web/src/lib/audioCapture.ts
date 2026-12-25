import {
  DEFAULT_NO_SPEECH_TIMEOUT_MS,
  DEFAULT_PRE_ROLL_MS,
  DEFAULT_SILENCE_DURATION_MS,
  SilenceDetector,
  trimLeadingChunks,
} from './audioSilence';
import {
  TARGET_VOICE_SAMPLE_RATE,
  concatFloat32Chunks,
  encodeMonoWavBase64,
  type EncodedWavResult,
} from './audioWav';

export type AudioCaptureErrorCode =
  | 'MIC_UNSUPPORTED'
  | 'MIC_PERMISSION_DENIED'
  | 'MIC_NOT_FOUND'
  | 'MIC_BUSY'
  | 'AUDIO_EMPTY'
  | 'CAPTURE_FAILED';

export class AudioCaptureError extends Error {
  readonly code: AudioCaptureErrorCode;

  constructor(code: AudioCaptureErrorCode, message: string) {
    super(message);
    this.name = 'AudioCaptureError';
    this.code = code;
  }
}

export type AudioCaptureResult = EncodedWavResult;

export type VoiceAutoStopReason = 'max_duration' | 'silence';

export interface VoiceLevelMeta {
  speaking: boolean;
  hasSpoken: boolean;
  silenceMs: number;
}

export interface VoiceRecorderOptions {
  maxDurationMs?: number;
  autoStopOnSilence?: boolean;
  silenceDurationMs?: number;
  noSpeechTimeoutMs?: number;
  trimLeadingSilence?: boolean;
  preRollMs?: number;
  onLevel?: (
    level: number,
    durationMs: number,
    maxDurationMs: number,
    meta?: VoiceLevelMeta,
  ) => void;
  onAutoStop?: (result: AudioCaptureResult, reason: VoiceAutoStopReason) => void;
  onNoSpeech?: () => void;
  onError?: (error: AudioCaptureError) => void;
}

const DEFAULT_MAX_DURATION_MS = 60_000;
const MIN_DURATION_LIMIT_MS = 1_000;
const MAX_DURATION_LIMIT_MS = 60_000;
const MIN_VALID_RECORDING_MS = 180;
const LEVEL_THROTTLE_MS = 70;

function resolveAudioContextCtor(): typeof AudioContext | null {
  if (typeof window === 'undefined') return null;
  const win = window as Window & { webkitAudioContext?: typeof AudioContext };
  return window.AudioContext ?? win.webkitAudioContext ?? null;
}

function classifyGetUserMediaError(err: unknown): AudioCaptureError {
  if (err instanceof AudioCaptureError) return err;
  const domErr = err as { name?: string; message?: string } | null;
  const name = domErr?.name ?? '';
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError' || name === 'SecurityError') {
    return new AudioCaptureError('MIC_PERMISSION_DENIED', domErr?.message || 'Microphone access denied');
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
    return new AudioCaptureError('MIC_NOT_FOUND', domErr?.message || 'No microphone device found');
  }
  if (name === 'NotReadableError' || name === 'TrackStartError' || name === 'AbortError') {
    return new AudioCaptureError('MIC_BUSY', domErr?.message || 'Microphone is busy or unavailable');
  }
  return new AudioCaptureError(
    'CAPTURE_FAILED',
    domErr?.message || (err instanceof Error ? err.message : 'Microphone capture failed'),
  );
}

function stopMediaStream(stream: MediaStream | null): void {
  if (!stream) return;
  stream.getTracks().forEach((track) => {
    try {
      track.stop();
    } catch {
      /* ignore */
    }
  });
}

async function closeAudioContext(ctx: AudioContext | null): Promise<void> {
  if (!ctx || ctx.state === 'closed') return;
  try {
    await ctx.close();
  } catch {
    /* ignore close race */
  }
}

/**
 * Host-side microphone capture controller producing 16 kHz 16-bit mono WAV audio.
 * Always stops all MediaStream tracks and closes AudioContext on stop, cancel, or auto-stop.
 */
export class VoiceRecorderController {
  private stream: MediaStream | null = null;
  private audioCtx: AudioContext | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private processorNode: ScriptProcessorNode | null = null;
  private muteGainNode: GainNode | null = null;
  private chunks: Float32Array[] = [];
  private sampleRate = 48000;
  private startedAtMs = 0;
  private lastLevelAtMs = 0;
  private maxDurationTimer: number | null = null;
  private silenceDetector: SilenceDetector | null = null;
  private recording = false;
  private stopping = false;
  private speechConfirmed = false;
  private bufferedSamples = 0;
  private maxDurationMs = DEFAULT_MAX_DURATION_MS;
  private callbacks: VoiceRecorderOptions = {};
  private generation = 0;

  isRecording(): boolean {
    return this.recording;
  }

  async start(options: VoiceRecorderOptions = {}): Promise<{ maxDurationMs: number }> {
    // Cancel any active or in-flight capture and capture a fresh generation token so
    // an interleaved cancel() or subsequent start() aborts this attempt after every await.
    this.cancel();
    const startGen = this.generation;

    const requestedMax = options.maxDurationMs ?? DEFAULT_MAX_DURATION_MS;
    const clampedMax = Math.max(
      MIN_DURATION_LIMIT_MS,
      Math.min(MAX_DURATION_LIMIT_MS, Math.round(requestedMax)),
    );
    const AudioCtxCtor = resolveAudioContextCtor();
    if (
      typeof navigator === 'undefined' ||
      !navigator.mediaDevices ||
      typeof navigator.mediaDevices.getUserMedia !== 'function' ||
      !AudioCtxCtor
    ) {
      throw new AudioCaptureError(
        'MIC_UNSUPPORTED',
        'Current browser environment does not support microphone recording',
      );
    }

    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: { ideal: 1 },
        },
      });
    } catch (err) {
      throw classifyGetUserMediaError(err);
    }

    if (startGen !== this.generation) {
      stopMediaStream(stream);
      throw new AudioCaptureError('CAPTURE_FAILED', 'Recording cancelled before capture started');
    }

    let audioCtx: AudioContext;
    try {
      audioCtx = new AudioCtxCtor({ sampleRate: TARGET_VOICE_SAMPLE_RATE });
    } catch {
      // Some browsers reject custom sampleRate in AudioContext; downsample later in encodeMonoWavBase64.
      try {
        audioCtx = new AudioCtxCtor();
      } catch (err) {
        stopMediaStream(stream);
        throw classifyGetUserMediaError(err);
      }
    }

    try {
      if (audioCtx.state === 'suspended') {
        await audioCtx.resume();
      }
      if (startGen !== this.generation) {
        stopMediaStream(stream);
        await closeAudioContext(audioCtx);
        throw new AudioCaptureError('CAPTURE_FAILED', 'Recording cancelled before capture started');
      }

      const source = audioCtx.createMediaStreamSource(stream);
      // ScriptProcessorNode keeps capture dependency-free without external AudioWorklet assets
      // (CSP / asset routing stays completely untouched).
      const processor = audioCtx.createScriptProcessor(2048, 1, 1);
      const muteGain = audioCtx.createGain();
      muteGain.gain.value = 0;

      const trimLeading = Boolean(options.autoStopOnSilence && options.trimLeadingSilence);
      const rawPreRoll = Number(options.preRollMs);
      const preRollMs =
        Number.isFinite(rawPreRoll) && rawPreRoll > 0 ? Math.round(rawPreRoll) : DEFAULT_PRE_ROLL_MS;
      const maxPreRollSamples = Math.max(
        1,
        Math.round((audioCtx.sampleRate || 48000) * (preRollMs / 1000)),
      );

      this.stream = stream;
      this.audioCtx = audioCtx;
      this.sourceNode = source;
      this.processorNode = processor;
      this.muteGainNode = muteGain;
      this.chunks = [];
      this.sampleRate = audioCtx.sampleRate || 48000;
      this.startedAtMs = Date.now();
      this.lastLevelAtMs = 0;
      this.maxDurationMs = clampedMax;
      this.callbacks = options;
      this.speechConfirmed = !trimLeading;
      this.bufferedSamples = 0;
      this.silenceDetector = options.autoStopOnSilence
        ? new SilenceDetector({
            enabled: true,
            silenceDurationMs: options.silenceDurationMs ?? DEFAULT_SILENCE_DURATION_MS,
            noSpeechTimeoutMs: options.noSpeechTimeoutMs ?? DEFAULT_NO_SPEECH_TIMEOUT_MS,
          })
        : null;
      this.recording = true;
      this.stopping = false;

      processor.onaudioprocess = (event: AudioProcessingEvent) => {
        if (startGen !== this.generation || !this.recording || this.stopping) return;
        const input = event.inputBuffer.getChannelData(0);
        if (input.length === 0) return;
        const copy = new Float32Array(input.length);
        copy.set(input);
        this.chunks.push(copy);
        this.bufferedSamples += copy.length;

        let sumSq = 0;
        for (let i = 0; i < copy.length; i += 1) {
          sumSq += copy[i] * copy[i];
        }
        const rms = Math.sqrt(sumSq / copy.length);
        const now = Date.now();
        const frameDurationMs = Math.max(1, Math.round((copy.length / this.sampleRate) * 1000));
        const vad = this.silenceDetector
          ? this.silenceDetector.process(rms, now, frameDurationMs)
          : null;

        if (trimLeading && !this.speechConfirmed) {
          if (vad?.hasSpoken) {
            this.speechConfirmed = true;
            // Reset speech timer & arm the 60s utterance cap only once speech actually starts.
            this.startedAtMs = now;
            this.maxDurationTimer = window.setTimeout(() => {
              this.triggerAutoStop('max_duration', startGen);
            }, clampedMax);
          } else if (this.bufferedSamples > maxPreRollSamples) {
            this.bufferedSamples = trimLeadingChunks(this.chunks, maxPreRollSamples);
          }
        }

        if (options.onLevel && now - this.lastLevelAtMs >= LEVEL_THROTTLE_MS) {
          this.lastLevelAtMs = now;
          const normalized = Math.max(0, Math.min(1, rms * 5.2));
          options.onLevel(
            normalized,
            now - this.startedAtMs,
            this.maxDurationMs,
            vad
              ? {
                  speaking: vad.speaking,
                  hasSpoken: vad.hasSpoken,
                  silenceMs: vad.silenceMs,
                }
              : undefined,
          );
        }

        if (vad?.action === 'stop_silence') {
          this.triggerAutoStop('silence', startGen);
          return;
        }
        if (vad?.action === 'stop_no_speech') {
          const onNoSpeech = this.callbacks.onNoSpeech;
          this.cancel();
          onNoSpeech?.();
          return;
        }
      };

      source.connect(processor);
      processor.connect(muteGain);
      muteGain.connect(audioCtx.destination);

      if (!trimLeading) {
        this.maxDurationTimer = window.setTimeout(() => {
          this.triggerAutoStop('max_duration', startGen);
        }, clampedMax);
      }

      return { maxDurationMs: clampedMax };
    } catch (err) {
      if (startGen === this.generation) {
        void this.releaseResources();
      }
      stopMediaStream(stream);
      void closeAudioContext(audioCtx);
      throw classifyGetUserMediaError(err);
    }
  }

  async stop(): Promise<AudioCaptureResult> {
    if (!this.recording || this.stopping) {
      throw new AudioCaptureError('AUDIO_EMPTY', 'No active recording to stop');
    }
    const stopGen = this.generation;
    this.stopping = true;
    const result = await this.finalizeStop();
    if (stopGen !== this.generation) {
      throw new AudioCaptureError('CAPTURE_FAILED', 'Recording was cancelled');
    }
    return result;
  }

  private triggerAutoStop(reason: VoiceAutoStopReason, expectedGen: number): void {
    if (expectedGen !== this.generation || !this.recording || this.stopping) return;
    this.stopping = true;
    const onAutoStop = this.callbacks.onAutoStop;
    const onError = this.callbacks.onError;
    void this.finalizeStop()
      .then((res) => {
        if (expectedGen !== this.generation) return;
        onAutoStop?.(res, reason);
      })
      .catch((err) => {
        if (expectedGen !== this.generation) return;
        onError?.(classifyGetUserMediaError(err));
      });
  }

  private async finalizeStop(): Promise<AudioCaptureResult> {
    this.recording = false;
    const elapsedMs = Math.max(0, Date.now() - this.startedAtMs);
    const inputSampleRate = this.sampleRate;
    const captured = concatFloat32Chunks(this.chunks);
    await this.releaseResources();

    const sampleDurationMs = Math.round((captured.length / inputSampleRate) * 1000);
    if (captured.length === 0 || Math.max(elapsedMs, sampleDurationMs) < MIN_VALID_RECORDING_MS) {
      throw new AudioCaptureError('AUDIO_EMPTY', 'Recording is too short or empty');
    }
    return encodeMonoWavBase64(captured, inputSampleRate, TARGET_VOICE_SAMPLE_RATE);
  }

  cancel(): void {
    this.generation += 1;
    this.recording = false;
    this.stopping = false;
    this.speechConfirmed = false;
    this.bufferedSamples = 0;
    this.chunks = [];
    this.callbacks = {};
    this.silenceDetector = null;
    void this.releaseResources();
  }

  private async releaseResources(): Promise<void> {
    if (this.maxDurationTimer !== null) {
      window.clearTimeout(this.maxDurationTimer);
      this.maxDurationTimer = null;
    }
    this.silenceDetector = null;
    this.speechConfirmed = false;
    this.bufferedSamples = 0;
    if (this.processorNode) {
      this.processorNode.onaudioprocess = null;
      try {
        this.processorNode.disconnect();
      } catch {
        /* ignore disconnect on already-closed graph */
      }
      this.processorNode = null;
    }
    if (this.sourceNode) {
      try {
        this.sourceNode.disconnect();
      } catch {
        /* ignore */
      }
      this.sourceNode = null;
    }
    if (this.muteGainNode) {
      try {
        this.muteGainNode.disconnect();
      } catch {
        /* ignore */
      }
      this.muteGainNode = null;
    }
    if (this.stream) {
      stopMediaStream(this.stream);
      this.stream = null;
    }
    if (this.audioCtx) {
      const ctx = this.audioCtx;
      this.audioCtx = null;
      await closeAudioContext(ctx);
    }
    this.chunks = [];
  }
}
