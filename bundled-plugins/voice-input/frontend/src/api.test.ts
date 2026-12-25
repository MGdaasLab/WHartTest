import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  cancelAudioCapture,
  codedError,
  copyToClipboard,
  errCode,
  errMsg,
  invokeAction,
  startAudioCapture,
  stopAudioCapture,
  transcribeAudio,
} from './api';
import { BridgeMock, installBridge, type RpcHandler } from './test/bridgeMock';

let bridge: BridgeMock;
let handler: RpcHandler;

beforeEach(() => {
  handler = () => ({}) as unknown;
  bridge = installBridge(new BridgeMock({ rpcHandler: (method, params) => handler(method, params) }));
});

describe('worker invocations', () => {
  it('routes invokeAction through bridge.invoke with the given method', async () => {
    handler = () => ({ ok: true }) as unknown;
    await invokeAction('status', 'GET');
    expect(bridge.invokeCalls[0]).toEqual({ action: 'status', method: 'GET', payload: {} });
  });

  it('transcribeAudio posts the wav contract fields', async () => {
    handler = () => ({ ok: true, text: 'hi' }) as unknown;
    await transcribeAudio({ audioBase64: 'AAAA', durationMs: 1200, language: 'en' });
    expect(bridge.invokeCalls[0].action).toBe('transcribe');
    expect(bridge.invokeCalls[0].method).toBe('POST');
    expect(bridge.invokeCalls[0].payload).toEqual({
      audioBase64: 'AAAA',
      durationMs: 1200,
      language: 'en',
      mimeType: 'audio/wav',
      sampleRate: 16000,
    });
  });
});

describe('host.audio bridge calls (audio:read scope)', () => {
  it('start passes capture options to host.audio.start', async () => {
    const rpc = vi.spyOn(bridge, 'rpc').mockResolvedValue({});
    await startAudioCapture({ maxDurationSec: 60, autoStopOnSilence: true, silenceMs: 1500 });
    expect(rpc).toHaveBeenCalledWith('host.audio.start',
      { maxDurationSec: 60, autoStopOnSilence: true, silenceMs: 1500 },
      15000,
    );
  });

  it('stop returns the audio payload', async () => {
    vi.spyOn(bridge, 'rpc').mockResolvedValue({ audioBase64: 'QUJD', durationMs: 900 });
    const audio = await stopAudioCapture();
    expect(audio.audioBase64).toBe('QUJD');
  });

  it('cancel silently tolerates failures', async () => {
    vi.spyOn(bridge, 'rpc').mockRejectedValue(new Error('busy'));
    await expect(cancelAudioCapture()).resolves.toBeUndefined();
  });
});

describe('error helpers', () => {
  it('errCode reads the code property', () => {
    expect(errCode(codedError('permission_denied'))).toBe('permission_denied');
    expect(errCode(new Error('plain'))).toBe('');
    expect(errCode('x')).toBe('');
  });

  it('errMsg normalizes unknown throws', () => {
    expect(errMsg(new Error('boom'))).toBe('boom');
    expect(errMsg({ message: 'wrapped' })).toBe('wrapped');
    expect(errMsg(42)).toBe('42');
  });
});

describe('copyToClipboard', () => {
  it('returns false for empty text', async () => {
    await expect(copyToClipboard('')).resolves.toBe(false);
  });

  it('writes through navigator.clipboard when available', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    await expect(copyToClipboard('hello')).resolves.toBe(true);
    expect(writeText).toHaveBeenCalledWith('hello');
  });

  it('returns false when the clipboard rejects', async () => {
    const writeText = vi.fn().mockRejectedValue(new Error('denied'));
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    await expect(copyToClipboard('hello')).resolves.toBe(false);
  });
});