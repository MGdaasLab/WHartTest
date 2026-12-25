/**
 * Small T2 bridge wrapper. The scaffold intentionally keeps one generic API layer:
 * replace actions below (or call read/write from page hooks) when the plugin has a backend.
 */
import type { Language } from './types';

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke(action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>): Promise<unknown>;
  aiComplete(params: Record<string, unknown>): Promise<{ text?: string; callId?: string }>;
  cancelAiCalls(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }>;
  download(params: { filename: string; mimeType?: string; contentBase64: string }): Promise<void>;
  listAvailable(pluginId: string): Promise<{ export: string; available: boolean }[]>;
  pluginCall(pluginId: string, exportName: string, payload?: Record<string, unknown>): Promise<unknown>;
  reportHeight(height?: number): void;
  onTheme(cb: (state: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onContextChanged(cb: (context: Record<string, unknown>) => void): () => void;
  onSlot(cb: (slot: { w: number; h: number; size: string }) => void): () => void;
  getContext(): Record<string, unknown> | null;
  utf8ToBase64(text: string): string;
}

declare global {
  interface Window {
    PLUGIN_BRIDGE?: PluginBridgeImpl;
  }
}

let language: Language = 'zh';
let versionId = '';
let scope: 'current' | 'all' = 'all';
let projectId = '';
let canWrite = true;
let readOnlyReasonKey = '';

export function getBridge(): PluginBridgeImpl {
  const bridge = window.PLUGIN_BRIDGE;
  if (!bridge) throw new Error('bridge not ready');
  return bridge;
}

export function updateScope(options: {
  lang?: Language;
  versionId?: string;
  scope?: 'current' | 'all';
  projectId?: string;
  canWrite?: boolean;
  readOnlyReasonKey?: string;
}): void {
  if (options.lang) language = options.lang;
  if (options.versionId !== undefined) versionId = options.versionId;
  if (options.scope) scope = options.scope;
  if (options.projectId !== undefined) projectId = options.projectId;
  if (options.canWrite !== undefined) canWrite = options.canWrite;
  if (options.readOnlyReasonKey !== undefined) readOnlyReasonKey = options.readOnlyReasonKey;
}

function compact(params?: Record<string, unknown>): Record<string, unknown> {
  const output: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(params || {})) {
    if (value === undefined || value === null || value === '') continue;
    output[key] = Array.isArray(value) ? value.join(',') : value;
  }
  return output;
}

function scopeParams(): Record<string, unknown> {
  return scope === 'current' && versionId ? { projectVersionId: versionId } : {};
}

/** Plugin read action: GET semantics through the trusted host bridge. */
export async function read(action: string, params?: Record<string, unknown>): Promise<unknown> {
  return getBridge().invoke(
    action,
    'GET',
    compact({ ...scopeParams(), projectId, language, ...params }),
  );
}

/** Plugin write action: POST semantics through the trusted host bridge. */
export async function write(action: string, payload?: Record<string, unknown>): Promise<unknown> {
  if (!canWrite) throw codedError(readOnlyReasonKey || 'read_only');
  return getBridge().invoke(
    action,
    'POST',
    compact({ language, projectId, ...payload, ...scopeParams() }),
  );
}

export function codedError(code: string, message?: string): Error & { code: string } {
  const error = new Error(message || code) as Error & { code: string };
  error.code = code;
  return error;
}

export function errCode(error: unknown): string {
  if (error && typeof error === 'object' && 'code' in error) {
    return String((error as { code: unknown }).code);
  }
  return '';
}

export function errMsg(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (error && typeof error === 'object' && 'message' in error) {
    return String((error as { message: unknown }).message);
  }
  return String(error);
}

export function isUnavailableAction(error: unknown): boolean {
  const code = errCode(error);
  return [
    'bridge_not_ready',
    'method_not_found',
    'action_not_found',
    'unknown_action',
    'not_implemented',
  ].includes(code);
}

export function resolveError(
  error: unknown,
  fallback: string,
  errorCodes: Record<string, string> = {},
): string {
  const code = errCode(error);
  return errorCodes[code] || errMsg(error) || fallback;
}

export async function downloadFile(
  filename: string,
  content: string,
  mimeType = 'text/plain',
): Promise<void> {
  await getBridge().download({
    filename,
    mimeType,
    contentBase64: getBridge().utf8ToBase64(content),
  });
}

/** AI completion through the host bridge (allowlist: `host.ai.complete`). */
export function aiComplete(
  params: Record<string, unknown>,
): Promise<{ text?: string; callId?: string }> {
  return getBridge().aiComplete(params);
}

/** Call another plugin's public API (allowlist: `host.plugin.call` + a `consumes` declaration). */
export function pluginCall(
  pluginId: string,
  exportName: string,
  payload?: Record<string, unknown>,
): Promise<unknown> {
  return getBridge().pluginCall(pluginId, exportName, payload);
}

export function fileToBase64(file: File): Promise<string> {
  return new Promise((resolveValue, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(codedError('file_read_failed'));
    reader.onload = () => {
      const result = String(reader.result || '');
      resolveValue(result.slice(result.indexOf(',') + 1));
    };
    reader.readAsDataURL(file);
  });
}
