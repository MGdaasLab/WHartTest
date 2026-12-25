/**
 * Pure PCM WAV encoding and downsampling helpers for browser voice capture.
 *
 * Kept dependency-free (no DOM/React globals) so Node unit tests can exercise
 * resampling and RIFF/WAVE binary formatting directly.
 */

export const TARGET_VOICE_SAMPLE_RATE = 16000;

export interface EncodedWavResult {
  audioBase64: string;
  mimeType: 'audio/wav';
  sampleRate: number;
  durationMs: number;
  byteLength: number;
}

/** Merge multi-channel Float32 planar audio into a single mono buffer. */
export function mergeChannelsToMono(channels: readonly Float32Array[]): Float32Array {
  if (channels.length === 0) return new Float32Array(0);
  if (channels.length === 1) return channels[0];
  const length = channels[0].length;
  const mono = new Float32Array(length);
  const scale = 1 / channels.length;
  for (let i = 0; i < length; i += 1) {
    let sum = 0;
    for (let ch = 0; ch < channels.length; ch += 1) {
      sum += channels[ch][i] ?? 0;
    }
    mono[i] = sum * scale;
  }
  return mono;
}

/** Resample mono Float32 PCM audio to `targetSampleRate` (default 16 kHz). */
export function downsampleFloat32(
  samples: Float32Array,
  inputSampleRate: number,
  targetSampleRate = TARGET_VOICE_SAMPLE_RATE,
): Float32Array {
  if (samples.length === 0) return new Float32Array(0);
  if (!Number.isFinite(inputSampleRate) || inputSampleRate <= 0) {
    throw new Error('Invalid input sample rate');
  }
  if (!Number.isFinite(targetSampleRate) || targetSampleRate <= 0) {
    throw new Error('Invalid target sample rate');
  }
  if (inputSampleRate === targetSampleRate) {
    return new Float32Array(samples);
  }
  const ratio = inputSampleRate / targetSampleRate;
  const outLength = Math.max(1, Math.round(samples.length / ratio));
  const out = new Float32Array(outLength);

  if (ratio > 1) {
    // Box-averaging filter reduces aliasing when downsampling (e.g. 48kHz/44.1kHz -> 16kHz).
    let offsetBuffer = 0;
    for (let i = 0; i < outLength; i += 1) {
      const nextOffset = Math.min(samples.length, Math.round((i + 1) * ratio));
      let accum = 0;
      let count = 0;
      for (let j = offsetBuffer; j < nextOffset; j += 1) {
        accum += samples[j];
        count += 1;
      }
      out[i] = count > 0 ? accum / count : samples[Math.min(offsetBuffer, samples.length - 1)];
      offsetBuffer = nextOffset;
    }
    return out;
  }

  for (let i = 0; i < outLength; i += 1) {
    const pos = i * ratio;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const s0 = samples[idx] ?? 0;
    const s1 = samples[Math.min(idx + 1, samples.length - 1)] ?? s0;
    out[i] = s0 + (s1 - s0) * frac;
  }
  return out;
}

/** Concatenate multiple Float32 chunks into a contiguous Float32Array. */
export function concatFloat32Chunks(chunks: readonly Float32Array[]): Float32Array {
  let total = 0;
  for (const chunk of chunks) total += chunk.length;
  const out = new Float32Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.length;
  }
  return out;
}

function writeAscii(view: DataView, offset: number, text: string): void {
  for (let i = 0; i < text.length; i += 1) {
    view.setUint8(offset + i, text.charCodeAt(i));
  }
}

/** Encode mono Float32 [-1, 1] samples into a 16-bit PCM RIFF/WAVE byte array. */
export function encodeMonoWavBytes(
  samples: Float32Array,
  sampleRate = TARGET_VOICE_SAMPLE_RATE,
): Uint8Array {
  const dataBytes = samples.length * 2;
  const buffer = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(buffer);

  writeAscii(view, 0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  writeAscii(view, 8, 'WAVE');
  writeAscii(view, 12, 'fmt ');
  view.setUint32(16, 16, true); // PCM fmt chunk size
  view.setUint16(20, 1, true); // AudioFormat = 1 (PCM)
  view.setUint16(22, 1, true); // NumChannels = 1 (mono)
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // ByteRate = SampleRate * NumChannels * BitsPerSample/8
  view.setUint16(32, 2, true); // BlockAlign = NumChannels * BitsPerSample/8
  view.setUint16(34, 16, true); // BitsPerSample
  writeAscii(view, 36, 'data');
  view.setUint32(40, dataBytes, true);

  let offset = 44;
  for (let i = 0; i < samples.length; i += 1) {
    const clamped = Math.max(-1, Math.min(1, samples[i]));
    const intSample = clamped < 0 ? Math.round(clamped * 0x8000) : Math.round(clamped * 0x7fff);
    view.setInt16(offset, intSample, true);
    offset += 2;
  }

  return new Uint8Array(buffer);
}

const BASE64_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

function encodeBase64Pure(bytes: Uint8Array): string {
  const parts: string[] = [];
  for (let i = 0; i < bytes.length; i += 3) {
    const b0 = bytes[i];
    const hasB1 = i + 1 < bytes.length;
    const hasB2 = i + 2 < bytes.length;
    const b1 = hasB1 ? bytes[i + 1] : 0;
    const b2 = hasB2 ? bytes[i + 2] : 0;
    const triplet = (b0 << 16) | (b1 << 8) | b2;
    parts.push(
      BASE64_ALPHABET[(triplet >> 18) & 0x3f],
      BASE64_ALPHABET[(triplet >> 12) & 0x3f],
      hasB1 ? BASE64_ALPHABET[(triplet >> 6) & 0x3f] : '=',
      hasB2 ? BASE64_ALPHABET[triplet & 0x3f] : '=',
    );
  }
  return parts.join('');
}

/** Encode arbitrary binary bytes to standard base64 in both browser and Node runtimes. */
export function uint8ArrayToBase64(bytes: Uint8Array): string {
  if (typeof btoa === 'function') {
    const chunkSize = 0x8000;
    const parts: string[] = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
      parts.push(String.fromCharCode(...slice));
    }
    return btoa(parts.join(''));
  }
  return encodeBase64Pure(bytes);
}

/** Resample to 16 kHz mono and encode as Base64 WAV ready for speech-to-text APIs. */
export function encodeMonoWavBase64(
  samples: Float32Array,
  inputSampleRate: number,
  targetSampleRate = TARGET_VOICE_SAMPLE_RATE,
): EncodedWavResult {
  const resampled = downsampleFloat32(samples, inputSampleRate, targetSampleRate);
  const wavBytes = encodeMonoWavBytes(resampled, targetSampleRate);
  const durationMs = Math.round((resampled.length / targetSampleRate) * 1000);
  return {
    audioBase64: uint8ArrayToBase64(wavBytes),
    mimeType: 'audio/wav',
    sampleRate: targetSampleRate,
    durationMs,
    byteLength: wavBytes.byteLength,
  };
}
