import { describe, expect, it } from 'vitest';
import { codedError } from './api';
import {
  TARGET_SAMPLE_RATE,
  decodeAudioFileToWavBase64,
  downmixToMono,
  encodeMonoWav16kBase64,
  resample,
} from './audio';

describe('downmixToMono', () => {
  it('averages two channels sample by sample', () => {
    const mono = downmixToMono([new Float32Array([0, 1, 0.5]), new Float32Array([1, 0, 0.5])]);
    expect(Array.from(mono)).toEqual([0.5, 0.5, 0.5]);
  });

  it('tolerates unequal channel lengths', () => {
    const mono = downmixToMono([new Float32Array([1, 1]), new Float32Array(new Float32Array(3))]);
    expect(mono.length).toBe(2);
  });

  it('returns the channel unchanged for mono input', () => {
    const channel = new Float32Array([0.25, -0.25]);
    expect(downmixToMono([channel])).toBe(channel);
  });
});

describe('resample', () => {
  it('keeps samples untouched at the target rate', () => {
    const samples = new Float32Array([0.1, 0.2, 0.3]);
    expect(resample(samples, TARGET_SAMPLE_RATE)).toBe(samples);
  });

  it('downsamples by averaging the input window', () => {
    const out = resample(new Float32Array([0, 0, 1, 1]), 32000, 16000);
    expect(out.length).toBe(2);
    expect(out[0]).toBeCloseTo(0);
    expect(out[1]).toBeCloseTo(1);
  });

  it('upsamples by linear interpolation', () => {
    const out = resample(new Float32Array([0, 1]), 8000, 16000);
    expect(out.length).toBe(4);
    expect(out[1]).toBeCloseTo(0.5);
  });
});

describe('encodeMonoWav16kBase64', () => {
  it('writes a 16 kHz mono 16-bit WAV header and payload', () => {
    const samples = new Float32Array([0, 0.5, -0.5]);
    const wav = encodeMonoWav16kBase64(samples, TARGET_SAMPLE_RATE);
    const bytes = Uint8Array.from(atob(wav.audioBase64), (c) => c.charCodeAt(0));
    const view = new DataView(bytes.buffer);
    expect(new TextDecoder().decode(bytes.subarray(0, 4))).toBe('RIFF');
    expect(new TextDecoder().decode(bytes.subarray(8, 12))).toBe('WAVE');
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(40, true)).toBe(samples.length * 2);
    expect(view.getInt16(44 + 2 * 1, true)).toBe(Math.round(0.5 * 0x7fff));
    expect(view.getInt16(44 + 2 * 2, true)).toBe(Math.round(-0.5 * 0x8000) + 0x10000 * 0);
    // 3 samples @ 16 kHz round to 0 ms; duration is asserted with a 0.5 s buffer below.
  });

  it('resamples non-16 kHz input before encoding', () => {
    const halfSecondAt32k = new Float32Array(16000);
    const wav = encodeMonoWav16kBase64(halfSecondAt32k, 32000);
    expect(wav.durationMs).toBe(500);
  });

  it('durations follow the 16 kHz target rate', () => {
    const wav = encodeMonoWav16kBase64(new Float32Array(8000), 16000);
    expect(wav.durationMs).toBe(500);
  });
});

describe('decodeAudioFileToWavBase64', () => {
  it('fails with a coded error when AudioContext is unavailable', async () => {
    const file = new File(["x"], "a.wav", { type: "audio/wav" });
    await expect(decodeAudioFileToWavBase64(file)).rejects.toMatchObject({
      code: 'audio_context_unavailable',
    });
  });
});

describe('codedError', () => {
  it('carries the code for callers', () => {
    expect(codedError('audio_decode_failed').code).toBe('audio_decode_failed');
  });
});