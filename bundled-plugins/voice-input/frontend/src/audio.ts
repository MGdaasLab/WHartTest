/**
 * Browser-side audio helpers: decode an uploaded audio file to 16 kHz mono WAV
 * base64 (the shape the T1 worker expects). Pure resampling/WAV encoding lives
 * here so tests can run without a real AudioContext.
 */
import { codedError } from './api';

export const TARGET_SAMPLE_RATE = 16000;

/** Average every provided channel into one mono track. */
export function downmixToMono(channels: Float32Array[]): Float32Array {
  if (channels.length === 0) return new Float32Array(0);
  if (channels.length === 1) return channels[0];
  const length = channels[0].length;
  const mono = new Float32Array(length);
  const scale = 1 / channels.length;
  for (let i = 0; i < length; i += 1) {
    let sum = 0;
    for (const channel of channels) sum += channel[i] || 0;
    mono[i] = sum * scale;
  }
  return mono;
}

/**
 * Linear resample towards `targetRate`. Downsampling averages the input window,
 * upsampling interpolates — same behaviour as the legacy vanilla UI.
 */
export function resample(samples: Float32Array, inputRate: number, targetRate = TARGET_SAMPLE_RATE): Float32Array {
  if (inputRate === targetRate || samples.length === 0) return samples;
  const ratio = inputRate / targetRate;
  const outLen = Math.max(1, Math.round(samples.length / ratio));
  const out = new Float32Array(outLen);
  if (ratio > 1) {
    let off = 0;
    for (let i = 0; i < outLen; i += 1) {
      const next = Math.min(samples.length, Math.round((i + 1) * ratio));
      let acc = 0;
      let cnt = 0;
      for (let j = off; j < next; j += 1) {
        acc += samples[j];
        cnt += 1;
      }
      out[i] = cnt > 0 ? acc / cnt : 0;
      off = next;
    }
    return out;
  }
  for (let i = 0; i < outLen; i += 1) {
    const pos = i * ratio;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const s0 = samples[idx] || 0;
    const s1 = samples[Math.min(idx + 1, samples.length - 1)] || s0;
    out[i] = s0 + (s1 - s0) * frac;
  }
  return out;
}

export interface EncodedWav {
  audioBase64: string;
  durationMs: number;
}

/** Encode mono float samples as a 16 kHz 16-bit PCM WAV (base64 payload). */
export function encodeMonoWav16kBase64(
  samples: Float32Array,
  inputRate: number,
  targetRate = TARGET_SAMPLE_RATE,
): EncodedWav {
  const resampled = resample(samples, inputRate, targetRate);
  const dataBytes = resampled.length * 2;
  const buf = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buf);
  const writeAscii = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, targetRate, true);
  view.setUint32(28, targetRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, 'data');
  view.setUint32(40, dataBytes, true);
  let ptr = 44;
  for (let i = 0; i < resampled.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, resampled[i]));
    view.setInt16(ptr, clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff), true);
    ptr += 2;
  }
  return {
    audioBase64: bytesToBase64(new Uint8Array(buf)),
    durationMs: Math.round((resampled.length / targetRate) * 1000),
  };
}

function bytesToBase64(bytes: Uint8Array): string {
  const chunks: string[] = [];
  for (let i = 0; i < bytes.length; i += 0x8000) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, Math.min(i + 0x8000, bytes.length))));
  }
  return btoa(chunks.join(''));
}

interface DecodedAudio {
  sampleRate: number;
  channels: Float32Array[];
}

function getAudioContext(): typeof AudioContext | null {
  const w = window as Window & { AudioContext?: typeof AudioContext; webkitAudioContext?: typeof AudioContext };
  return w.AudioContext || w.webkitAudioContext || null;
}

function decodeWithAudioContext(ctx: AudioContext, buffer: ArrayBuffer): Promise<DecodedAudio> {
  // Safari still resolves decodeAudioData through the callback form only.
  return new Promise((resolve, reject) => {
    const maybe = ctx.decodeAudioData(buffer as ArrayBuffer) as unknown;
    if (maybe && typeof (maybe as Promise<AudioBuffer>).then === 'function') {
      (maybe as Promise<AudioBuffer>).then(
        (audio) => resolve(fromAudioBuffer(audio)),
        (err: unknown) => reject(err instanceof Error ? err : codedError('audio_decode_failed')),
      );
      return;
    }
    try {
      ctx.decodeAudioData(
        buffer,
        (audio) => resolve(fromAudioBuffer(audio)),
        () => reject(codedError('audio_decode_failed')),
      );
    } catch {
      reject(codedError('audio_decode_failed'));
    }
  });
}

function fromAudioBuffer(audio: AudioBuffer): DecodedAudio {
  const channels: Float32Array[] = [];
  for (let c = 0; c < audio.numberOfChannels; c += 1) channels.push(audio.getChannelData(c));
  return { sampleRate: audio.sampleRate, channels };
}

export function readFileAsArrayBuffer(file: File): Promise<ArrayBuffer> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(codedError('audio_read_failed'));
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) resolve(reader.result);
      else reject(codedError('audio_read_failed'));
    };
    reader.readAsArrayBuffer(file);
  });
}

/** Decode any browser-supported audio file into 16 kHz mono WAV base64. */
export async function decodeAudioFileToWavBase64(file: File): Promise<EncodedWav> {
  const Ctx = getAudioContext();
  if (!Ctx) throw codedError('audio_context_unavailable');
  const buffer = await readFileAsArrayBuffer(file);
  const ctx = new Ctx();
  try {
    const decoded = await decodeWithAudioContext(ctx, buffer);
    const mono = downmixToMono(decoded.channels);
    return encodeMonoWav16kBase64(mono, decoded.sampleRate);
  } finally {
    try {
      await ctx.close();
    } catch {
      /* closing is best-effort */
    }
  }
}
