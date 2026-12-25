/**
 * Pure adaptive voice-activity / trailing-silence detector.
 *
 * Kept free of DOM/browser globals so Node unit tests can exercise speech onset
 * confirmation, adaptive ambient noise floor tracking, and timeout rules directly.
 */

export const DEFAULT_SILENCE_DURATION_MS = 1500;
export const MIN_SILENCE_DURATION_MS = 600;
export const MAX_SILENCE_DURATION_MS = 5000;
export const DEFAULT_NO_SPEECH_TIMEOUT_MS = 8000;
export const DEFAULT_CONTINUOUS_IDLE_TIMEOUT_MS = 45_000;
export const DEFAULT_PRE_ROLL_MS = 2500;
export const DEFAULT_MIN_SPEECH_RMS = 0.015;
export const DEFAULT_MIN_SPEECH_CONFIRM_MS = 120;

/**
 * Drop oldest chunks from the front of `chunks` while total buffered samples exceed `maxSamples`
 * (always keeping at least one chunk), and return the remaining total sample count.
 */
export function trimLeadingChunks(chunks: Float32Array[], maxSamples: number): number {
  let total = 0;
  for (let i = 0; i < chunks.length; i += 1) {
    total += chunks[i].length;
  }
  const cap = Number.isFinite(maxSamples) && maxSamples > 0 ? Math.round(maxSamples) : 0;
  let dropCount = 0;
  while (chunks.length - dropCount > 1 && total > cap) {
    total -= chunks[dropCount].length;
    dropCount += 1;
  }
  if (dropCount > 0) {
    chunks.splice(0, dropCount);
  }
  return total;
}

export interface SilenceDetectorOptions {
  enabled?: boolean;
  silenceDurationMs?: number;
  noSpeechTimeoutMs?: number;
  minSpeechRms?: number;
  minSpeechConfirmMs?: number;
}

export interface SilenceDetectorTick {
  speaking: boolean;
  hasSpoken: boolean;
  silenceMs: number;
  noiseFloorRms: number;
  action: 'continue' | 'stop_silence' | 'stop_no_speech';
}

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

/** Clamp a silence threshold in milliseconds into `[600, 5000]` (default `1500`). */
export function clampSilenceDurationMs(raw: unknown): number {
  if (raw === null || raw === undefined || typeof raw === 'boolean') {
    return DEFAULT_SILENCE_DURATION_MS;
  }
  if (typeof raw === 'string' && raw.trim() === '') {
    return DEFAULT_SILENCE_DURATION_MS;
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) {
    return DEFAULT_SILENCE_DURATION_MS;
  }
  return clamp(Math.round(num), MIN_SILENCE_DURATION_MS, MAX_SILENCE_DURATION_MS);
}

/**
 * Tracks frame-level RMS energy to distinguish speech from steady background noise
 * and trigger auto-stop after trailing silence or initial no-speech timeout.
 */
export class SilenceDetector {
  private readonly enabled: boolean;
  private readonly silenceDurationMs: number;
  private readonly noSpeechTimeoutMs: number;
  private readonly minSpeechRms: number;
  private readonly minSpeechConfirmMs: number;

  private startedAtMs: number | null = null;
  private noiseFloorRms = 0.006;
  private speaking = false;
  private hasSpoken = false;
  private speechAccumMs = 0;
  private lastSpeechAtMs: number | null = null;

  constructor(options: SilenceDetectorOptions = {}) {
    this.enabled = options.enabled !== false;
    this.silenceDurationMs = clampSilenceDurationMs(options.silenceDurationMs);
    const rawNoSpeech = Number(options.noSpeechTimeoutMs);
    this.noSpeechTimeoutMs =
      Number.isFinite(rawNoSpeech) && rawNoSpeech >= 1000
        ? Math.round(rawNoSpeech)
        : DEFAULT_NO_SPEECH_TIMEOUT_MS;
    const rawMinRms = Number(options.minSpeechRms);
    this.minSpeechRms =
      Number.isFinite(rawMinRms) && rawMinRms > 0 ? rawMinRms : DEFAULT_MIN_SPEECH_RMS;
    const rawConfirm = Number(options.minSpeechConfirmMs);
    this.minSpeechConfirmMs =
      Number.isFinite(rawConfirm) && rawConfirm > 0
        ? Math.round(rawConfirm)
        : DEFAULT_MIN_SPEECH_CONFIRM_MS;
  }

  process(rms: number, nowMs: number, frameDurationMs: number): SilenceDetectorTick {
    if (!this.enabled) {
      return {
        speaking: false,
        hasSpoken: false,
        silenceMs: 0,
        noiseFloorRms: this.noiseFloorRms,
        action: 'continue',
      };
    }

    const safeRms = Number.isFinite(rms) && rms >= 0 ? rms : 0;
    const stepMs = Number.isFinite(frameDurationMs) ? Math.max(1, frameDurationMs) : 1;

    if (this.startedAtMs === null) {
      this.startedAtMs = nowMs;
      this.noiseFloorRms = clamp(Math.min(safeRms, 0.012), 0.003, 0.012);
    }

    const speechThreshold = Math.max(this.minSpeechRms, this.noiseFloorRms * 2.5 + 0.006);
    const continueThreshold = Math.max(
      this.minSpeechRms * 0.72,
      this.noiseFloorRms * 1.85 + 0.004,
    );
    const activeThreshold = this.speaking ? continueThreshold : speechThreshold;

    if (safeRms >= activeThreshold) {
      this.speaking = true;
      this.speechAccumMs += stepMs;
      if (!this.hasSpoken && this.speechAccumMs >= this.minSpeechConfirmMs) {
        this.hasSpoken = true;
      }
      this.lastSpeechAtMs = nowMs;
    } else {
      this.speaking = false;
      if (!this.hasSpoken) {
        // Decay short non-speech transients so isolated clicks do not trip speech confirmation.
        this.speechAccumMs = Math.max(0, this.speechAccumMs - stepMs * 0.5);
      }
      const alpha = safeRms < this.noiseFloorRms ? 0.2 : 0.06;
      const target = Math.min(safeRms, 0.035);
      this.noiseFloorRms = clamp(this.noiseFloorRms * (1 - alpha) + target * alpha, 0.003, 0.035);
    }

    if (this.hasSpoken && this.lastSpeechAtMs !== null) {
      const silenceMs = Math.max(0, nowMs - this.lastSpeechAtMs);
      return {
        speaking: this.speaking,
        hasSpoken: this.hasSpoken,
        silenceMs,
        noiseFloorRms: this.noiseFloorRms,
        action: silenceMs >= this.silenceDurationMs ? 'stop_silence' : 'continue',
      };
    }

    const elapsedMs = Math.max(0, nowMs - this.startedAtMs);
    return {
      speaking: this.speaking,
      hasSpoken: this.hasSpoken,
      silenceMs: 0,
      noiseFloorRms: this.noiseFloorRms,
      action: elapsedMs >= this.noSpeechTimeoutMs ? 'stop_no_speech' : 'continue',
    };
  }
}
