/**
 * Thin wrapper around the plugin's bridge.js (window.PLUGIN_BRIDGE).
 * Voice-input only needs the generic RPC surface: worker invokes, host setup
 * controls, the fail-closed microphone bridge (audio:read), and theme events.
 */
import type { AudioPayload, HostSetupStatus, Language } from './types';

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke(
    action: string,
    method?: 'GET' | 'POST',
    payload?: Record<string, unknown>,
    timeoutMs?: number,
  ): Promise<unknown>;
  reportHeight(height?: number): void;
  onTheme(cb: (s: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onAudioEvent(cb: (e: { topic: string; payload: AudioPayload }) => void): () => void;
  onContextChanged(cb: (ctx: Record<string, unknown>) => void): () => void;
  getContext(): Record<string, unknown> | null;
}

declare global {
  interface Window {
    PLUGIN_BRIDGE?: PluginBridgeImpl;
  }
}

export function getBridge(): PluginBridgeImpl {
  const b = window.PLUGIN_BRIDGE;
  if (!b) throw new Error('bridge not ready');
  return b;
}

/** Call this plugin's own T1 worker action (`plugin.invoke` under the hood). */
export function invokeAction<T = Record<string, unknown>>(
  action: string,
  method: 'GET' | 'POST' = 'GET',
  payload: Record<string, unknown> = {},
  timeoutMs = 20000,
): Promise<T> {
  return getBridge().invoke(action, method, payload, timeoutMs) as Promise<T>;
}

export function fetchHostContext(timeoutMs = 15000): Promise<Record<string, unknown>> {
  return getBridge().rpc<Record<string, unknown>>('host.context', {}, timeoutMs);
}

export function fetchSetupStatus(timeoutMs = 8000): Promise<HostSetupStatus> {
  return getBridge().rpc<HostSetupStatus>('host.plugin.setup', {}, timeoutMs);
}

export function retrySetup(timeoutMs = 15000): Promise<{ setup?: HostSetupStatus }> {
  return getBridge().rpc<{ setup?: HostSetupStatus }>('host.plugin.retrySetup', {}, timeoutMs);
}

/** Microphone capture is fail-closed: the manifest declares exactly `audio:read`. */
export function startAudioCapture(
  params: { maxDurationSec: number; autoStopOnSilence: boolean; silenceMs: number },
  timeoutMs = 15000,
): Promise<unknown> {
  return getBridge().rpc('host.audio.start', params, timeoutMs);
}

export function stopAudioCapture(timeoutMs = 15000): Promise<AudioPayload> {
  return getBridge().rpc<AudioPayload>('host.audio.stop', {}, timeoutMs);
}

export async function cancelAudioCapture(timeoutMs = 5000): Promise<void> {
  try {
    await getBridge().rpc('host.audio.cancel', {}, timeoutMs);
  } catch {
    /* cancel is best-effort; a failed cancel only leaves the recorder running */
  }
}

/** Worker transcribe takes up to the manifest RPC timeout (90s) plus margin. */
export const TRANSCRIBE_TIMEOUT_MS = 110000;

export function transcribeAudio(payload: {
  audioBase64: string;
  durationMs: number;
  language: Language;
}): Promise<Record<string, unknown>> {
  return invokeAction('transcribe', 'POST', {
    ...payload,
    mimeType: 'audio/wav',
    sampleRate: 16000,
  }, TRANSCRIBE_TIMEOUT_MS);
}

export function codedError(code: string, message?: string): Error & { code: string } {
  const err = new Error(message || code) as Error & { code: string };
  err.code = code;
  return err;
}

export function errCode(e: unknown): string {
  if (e && typeof e === 'object' && 'code' in e) return String((e as { code: unknown }).code);
  return '';
}

export function errMsg(e: unknown): string {
  if (e instanceof Error) return e.message;
  if (e && typeof e === 'object' && 'message' in e) return String((e as { message: unknown }).message);
  return String(e);
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}