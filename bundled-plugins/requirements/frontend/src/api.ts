import type { BridgeResponse, Language } from './types';

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke(action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>, timeoutMs?: number): Promise<unknown>;
  aiComplete(params: Record<string, unknown>): Promise<{ text?: string; callId?: string }>;
  cancelAiCalls(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }>;
  download(params: { filename: string; mimeType?: string; contentBase64: string }): Promise<void>;
  listAvailable(pluginId: string, timeoutMs?: number): Promise<{ export: string; available: boolean; reason?: string }[]>;
  pluginCall(pluginId: string, exportName: string, payload?: Record<string, unknown>, timeoutMs?: number): Promise<unknown>;
  navigateToPlugin(pluginId: string, query?: Record<string, unknown>, timeoutMs?: number): Promise<unknown>;
  openChat(
    params: { prompt: string; autoSend?: boolean; title?: string; tools?: string[] },
    timeoutMs?: number,
  ): Promise<unknown>;
  openChatSession(handoffId: string, timeoutMs?: number): Promise<unknown>;
  reportHeight(height?: number): void;
  onTheme(cb: (s: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onContextChanged(cb: (ctx: Record<string, unknown>) => void): () => void;
  onSlot(cb: (slot: Record<string, unknown>) => void): () => void;
  onDataChanged(cb: (payload: Record<string, unknown>) => void): () => void;
  getContext(): Record<string, unknown> | null;
  utf8ToBase64(text: string): string;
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

/* --- Module-level scope (updated by HostContext when the host context changes) --- */

let _lang: Language = 'zh';
let _versionId = '';
let _scope: 'current' | 'all' = 'current';
let _projectId = '';
let _canWrite = true;
let _readOnlyReasonKey = '';

export function updateScope(o: {
  lang?: Language;
  versionId?: string;
  scope?: 'current' | 'all';
  projectId?: string;
  canWrite?: boolean;
  readOnlyReasonKey?: string;
}): void {
  if (o.lang) _lang = o.lang;
  if (o.versionId !== undefined) _versionId = o.versionId;
  if (o.scope) _scope = o.scope;
  if (o.projectId !== undefined) _projectId = o.projectId;
  if (o.canWrite !== undefined) _canWrite = o.canWrite;
  if (o.readOnlyReasonKey !== undefined) _readOnlyReasonKey = o.readOnlyReasonKey;
}

export function getLang(): Language { return _lang; }
export function getCanWrite(): boolean { return _canWrite; }
export function getReadOnlyReasonKey(): string { return _readOnlyReasonKey; }
export function getVersionId(): string { return _versionId; }
export function getScopePref(): 'current' | 'all' { return _scope; }
export function getProjectId(): string { return _projectId; }

export function effectiveProjectVersionId(): string {
  return _scope === 'current' && _versionId ? _versionId : '';
}

function compact(params?: Record<string, unknown>): Record<string, unknown> {
  if (!params) return {};
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    out[k] = Array.isArray(v) ? v.join(',') : v;
  }
  return out;
}

/** Raw plugin.invoke; GET params become the query string (keep values scalar). */
export async function invoke<T = unknown>(
  action: string,
  method: 'GET' | 'POST' = 'POST',
  payload?: Record<string, unknown>,
  timeoutMs = 60000,
): Promise<T> {
  return (await getBridge().invoke(
    action,
    method,
    method === 'GET' ? compact(payload) : payload || {},
    timeoutMs,
  )) as T;
}

/** Recover a soft business failure ({ok:false, code, message}) that older worker actions return. */
export function ensureOk<T>(res: T): T {
  const r = res as BridgeResponse;
  if (r && typeof r === 'object' && r.ok === false) {
    const err = new Error(r.message || r.code || 'Request failed') as Error & { code?: string };
    err.code = r.code || 'plugin_error';
    throw err;
  }
  return res;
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

export function formatAiError(e: unknown, copy: { aiStopped: string; aiCancelled: string; aiTimeout: string; aiModelConfigHint: string }): string {
  const code = errCode(e);
  if (code === 'plugin_ai_stopped') return copy.aiStopped;
  if (code === 'plugin_ai_cancelled') return copy.aiCancelled;
  if (code === 'timeout') return copy.aiTimeout;
  const raw = errMsg(e) || 'AI request failed';
  const low = raw.toLowerCase();
  if (
    low.includes('model') ||
    low.includes('not_configured') ||
    low.includes('no default') ||
    low.includes('未配置') ||
    low.includes('api key') ||
    low.includes('provider')
  ) {
    return raw + copy.aiModelConfigHint;
  }
  return raw;
}

export async function aiComplete(params: Record<string, unknown>): Promise<{ text?: string; callId?: string }> {
  return getBridge().aiComplete(params);
}

export async function cancelAiCalls(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }> {
  return getBridge().cancelAiCalls(callIds);
}

export async function listAvailable(pluginId: string): Promise<{ export: string; available: boolean; reason?: string }[]> {
  return getBridge().listAvailable(pluginId);
}

export async function pluginCall<T = unknown>(pluginId: string, exportName: string, payload?: Record<string, unknown>, timeoutMs?: number): Promise<T> {
  return (await getBridge().pluginCall(pluginId, exportName, payload, timeoutMs)) as T;
}

export async function navigateToPlugin(pluginId: string, query?: Record<string, unknown>): Promise<unknown> {
  return getBridge().navigateToPlugin(pluginId, query);
}

export async function openChat(
  prompt: string,
  autoSend = true,
  options?: { title?: string; tools?: string[]; ref?: string },
): Promise<unknown> {
  const payload: { prompt: string; autoSend?: boolean; title?: string; tools?: string[]; ref?: string } = {
    prompt,
    autoSend,
  };
  const cleanTitle = options?.title?.trim();
  if (cleanTitle) payload.title = cleanTitle;
  if (Array.isArray(options?.tools) && options.tools.length) payload.tools = options.tools;
  const cleanRef = options?.ref?.trim();
  if (cleanRef) payload.ref = cleanRef;
  return getBridge().openChat(payload);
}

export async function openChatSession(handoffId: string): Promise<unknown> {
  return getBridge().openChatSession(handoffId);
}

export async function rpcHost<T = unknown>(method: string, params: Record<string, unknown> = {}, timeoutMs = 30000): Promise<T> {
  return getBridge().rpc<T>(method, params, timeoutMs);
}

export async function downloadFile(payload: { filename: string; mimeType?: string; contentBase64: string }): Promise<void> {
  return getBridge().download(payload);
}

function uint8ChunksToBase64(chunks: Uint8Array[]): string {
  let total = 0;
  for (const chunk of chunks) total += chunk.length;
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.length;
  }
  const parts: string[] = [];
  const step = 0x8000;
  for (let i = 0; i < merged.length; i += step) {
    parts.push(String.fromCharCode.apply(null, merged.subarray(i, i + step) as unknown as number[]));
  }
  return window.btoa(parts.join(''));
}

const DOWNLOAD_MIME_BY_EXT: Record<string, string> = {
  txt: 'text/plain', log: 'text/plain', csv: 'text/csv', md: 'text/markdown', markdown: 'text/markdown',
  html: 'text/html', htm: 'text/html', json: 'application/json', xml: 'application/xml', pdf: 'application/pdf',
  zip: 'application/zip', xlsx: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  xls: 'application/vnd.ms-excel',
  docx: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
};

export function inferDownloadMime(filename: string): string {
  const clean = String(filename || '').trim().toLowerCase();
  const dot = clean.lastIndexOf('.');
  if (dot <= 0 || dot === clean.length - 1) return '';
  return DOWNLOAD_MIME_BY_EXT[clean.slice(dot + 1)] || '';
}

export async function downloadDocumentOriginal(documentId: string, versionId = ''): Promise<void> {
  const chunks: Uint8Array[] = [];
  let offset = 0;
  let filename = 'document';
  let guard = 0;
  while (guard < 200) {
    guard += 1;
    const res = await invoke<{ filename?: string; dataBase64?: string; chunkBytes?: number; eof?: boolean; nextOffset?: number }>(
      'documents/download', 'GET', { documentId, versionId: versionId || undefined, offset, chunkBytes: 384 * 1024 },
    );
    filename = res.filename || filename;
    const b64 = String(res.dataBase64 || '');
    if (b64) {
      const bin = window.atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
      chunks.push(bytes);
    }
    if (res.eof || !res.chunkBytes) break;
    offset = Number(res.nextOffset || offset + res.chunkBytes);
  }
  const inferredMime = inferDownloadMime(filename);
  if (inferredMime) {
    await downloadFile({ filename, mimeType: inferredMime, contentBase64: uint8ChunksToBase64(chunks) });
    return;
  }
  const blob = new Blob(chunks.map((c) => c as unknown as BlobPart), { type: 'application/octet-stream' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const mediaUrlCache = new Map<string, Promise<string>>();

export async function loadMediaUrl(sha256: string): Promise<string> {
  const clean = String(sha256 || '').trim().toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(clean)) throw new Error('Invalid media id');
  const cached = mediaUrlCache.get(clean);
  if (cached) return cached;
  const task = (async () => {
    const chunks: Uint8Array[] = [];
    let offset = 0;
    let mimeType = 'image/png';
    let guard = 0;
    while (guard < 40) {
      guard += 1;
      const res = await invoke<{ dataBase64?: string; mimeType?: string; chunkBytes?: number; eof?: boolean; nextOffset?: number }>(
        'documents/media', 'GET', { sha256: clean, offset, chunkBytes: 384 * 1024 },
      );
      if (res.mimeType) mimeType = res.mimeType;
      const b64 = String(res.dataBase64 || '');
      if (b64) {
        const bin = window.atob(b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
        chunks.push(bytes);
      }
      if (res.eof || !res.chunkBytes) break;
      offset = Number(res.nextOffset || offset + res.chunkBytes);
    }
    const blob = new Blob(chunks.map((c) => c as unknown as BlobPart), { type: mimeType });
    return URL.createObjectURL(blob);
  })();
  mediaUrlCache.set(clean, task);
  return task;
}
