/**
 * Thin typed wrapper around the plugin's T2 bridge (window.PLUGIN_BRIDGE), ported from the
 * vanilla `ui/core.js` RPC layer: version-scope params, the write gate, download and the
 * error mapping. Scope state is module-level and synced by the HostProvider.
 */
import type { Language } from './types';
import { getCopy } from './i18n';
import {
  createRequirementInterop,
  catalogNameMaps,
  type RequirementInterop,
  type RequirementNameMaps,
} from '@wharttest/plugin-frontend-kit';

// 既有调用方（casepicker）从这里取名称映射类型；实现收口在共享套件。
export type { RequirementNameMaps };

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke(action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>): Promise<unknown>;
  download(params: { filename: string; mimeType?: string; contentBase64: string }): Promise<void>;
  listAvailable(pluginId?: string): Promise<{ pluginId?: string; export: string; available: boolean }[]>;
  pluginCall(pluginId: string, exportName: string, payload?: Record<string, unknown>): Promise<unknown>;
  openChatSession(params: {
    sessionId: string;
    drawerOnly?: boolean;
  }): Promise<{ ok?: boolean; sessionId?: string; drawer?: boolean } | null>;
  onTheme(cb: (s: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onContextChanged(cb: (ctx: Record<string, unknown>) => void): () => void;
  onSlot(cb: (slot: { w: number; h: number; size: string }) => void): () => void;
  /** Host → plugin 单向弱通知（AI 写工具落库本插件或需求坐标等源数据）；丢件不补投。 */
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

/* --- module-level scope, synced from the host context by HostProvider --- */

let _lang: Language = 'zh';
let _versionId = '';
let _scopePref: 'current' | 'all' = 'all';
let _versionWait = false;

/** Compute the effective version scope: `current` only when a version is actually selected. */
export function computeScope(): 'current' | 'all' {
  return _scopePref === 'current' && hasVersion() ? 'current' : 'all';
}

export function updateScope(options: {
  lang?: Language;
  versionId?: string;
  scopePref?: 'current' | 'all';
  versionWait?: boolean;
}): void {
  if (options.lang) _lang = options.lang;
  if (options.versionId !== undefined) _versionId = options.versionId;
  if (options.scopePref !== undefined) _scopePref = options.scopePref;
  if (options.versionWait !== undefined) _versionWait = options.versionWait;
}

export function getLang(): Language {
  return _lang;
}

export function hasVersion(): boolean {
  return Boolean(_versionId) || _versionWait;
}

/**
 * Writes need a selected current version even in the "all versions" view: creations go to the
 * selected version, by-id edits keep working (contract §4).
 */
export function canWriteLibrary(): boolean {
  return hasVersion();
}

/* --- invoke wrappers --- */

/** GET query params: the bridge only serializes scalars; arrays join into comma strings. */
function compactParams(params?: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(params || {})) {
    if (value === undefined || value === null || value === '') continue;
    out[key] = Array.isArray(value) ? value.join(',') : value;
  }
  return out;
}

/** Contract §4: reads narrow to the selected version, or fetch every version. */
function scopeParams(): Record<string, unknown> {
  return computeScope() === 'current' ? { projectVersionId: _versionId } : { allVersions: true };
}

function versionParams(): Record<string, unknown> {
  return _versionId ? { projectVersionId: _versionId } : {};
}

/**
 * Version-scoped params for POST-shaped read actions (import preview dedup): only when the
 * "current version" scope is active — the all-versions view has no target version.
 */
export function currentVersionParams(): Record<string, unknown> {
  return computeScope() === 'current' ? { projectVersionId: _versionId } : {};
}

export async function read(action: string, params?: Record<string, unknown>): Promise<unknown> {
  return getBridge().invoke(action, 'GET', compactParams({ ...scopeParams(), ...(params || {}) }));
}

/**
 * Reads pinned to one explicit version (the data-model reference dropdown / expansion): no scope
 * injection — the all-versions view must not widen a same-version lookup, and `write`'s version
 * gate does not apply because this is a read.
 */
export async function readVersion(
  action: string,
  versionId: string,
  params?: Record<string, unknown>,
): Promise<unknown> {
  return getBridge().invoke(
    action,
    'GET',
    compactParams({ projectVersionId: versionId, ...(params || {}) }),
  );
}

export async function write(action: string, payload?: Record<string, unknown>): Promise<unknown> {
  if (!_versionId) throw codedError('version_required');
  return getBridge().invoke(action, 'POST', { ...(payload || {}), ...versionParams() });
}

/** POST-shaped read actions (ai/prepare-*, import previews): caller brings its own version. */
export async function prepare(action: string, payload?: Record<string, unknown>): Promise<unknown> {
  return getBridge().invoke(action, 'POST', { ...(payload || {}) });
}

/**
 * 让宿主的 AI 对话面板弹出并聚焦一条会话（生成任务交给对话面板后用）。只在抽屉可用时打开：
 * 抽屉不可用（没有对话权限 / 旧宿主 / 正在完整对话页）时宿主不跳页，这里返回 false，
 * 调用方留在原地用自己的界面继续盯任务。
 */
export async function openChatSession(sessionId: string): Promise<boolean> {
  const bridge = getBridge();
  if (typeof bridge.openChatSession !== 'function') return false;
  try {
    const res = await bridge.openChatSession({ sessionId, drawerOnly: true });
    return Boolean(res && res.drawer);
  } catch {
    // 宿主拒绝（清单没授权 / 会话已不可用）：同「抽屉不可用」处理，不打断生成任务。
    return false;
  }
}

/** Project-level actions (debug send / draft / preview): no version required. */
export async function projectWrite(
  action: string,
  payload?: Record<string, unknown>,
): Promise<unknown> {
  return getBridge().invoke(action, 'POST', { ...(payload || {}) });
}

/* --- errors --- */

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

/**
 * Host-layer denials do not go through the worker: the host wraps HTTP failures into
 * INTERNAL_ERROR with a message only, so they are recognized by copy (contract §9.15). Codes
 * are checked first — a host that later passes real codes needs no page change.
 */
const HOST_MESSAGE_RULES: [RegExp, 'pluginReadOnly' | 'pluginNotEnabled' | 'forbidden'][] = [
  [/在当前项目中仅允许只读访问/, 'pluginReadOnly'],
  [/未在当前项目中授权使用/, 'pluginNotEnabled'],
  [/^Missing permission:/i, 'forbidden'],
];

/** Codes whose worker message carries the concrete detail; Chinese shows it as-is. */
const VERBOSE_CODES = new Set([
  'invalid_input',
  'parse_failed',
  'unsupported_file',
  'file_too_large',
  'not_found',
  'version_not_empty',
  'model_in_use',
  'invalid_url',
  'result_too_large',
  'request_error',
  'hook_failed',
]);

export function resolveError(e: unknown): string {
  const copy = getCopy(_lang);
  const code = errCode(e);
  const message = errMsg(e).trim();
  // A page-reload superseded the in-flight request: not a user-facing error.
  if (code === 'superseded') return '';
  if (code && Object.prototype.hasOwnProperty.call(copy.errorCodes, code)) {
    // URL import failures carry the concrete reason (HTTP status, redirects, read timeout...):
    // show the worker's Chinese message as-is, map English by keywords.
    if (code === 'fetch_failed' && message && typeof copy.fetchFailedDetail === 'function') {
      const detail = copy.fetchFailedDetail(message);
      if (detail) return detail;
    }
    if (_lang === 'zh' && VERBOSE_CODES.has(code) && message) return message;
    return copy.errorCodes[code];
  }
  for (const [pattern, key] of HOST_MESSAGE_RULES) {
    if (!pattern.test(message)) continue;
    if (key !== 'forbidden') return copy[key];
    const denied = /^Missing permission:\s*(.+)$/i.exec(message);
    const permission = denied ? denied[1].replace(/^any of\s+/i, '') : '';
    return permission ? `${copy.forbidden}（${permission}）` : copy.forbidden;
  }
  return message || copy.errUnknown;
}

/* --- files --- */

export function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => {
      const res = String(r.result || '');
      const idx = res.indexOf(',');
      resolve(idx >= 0 ? res.slice(idx + 1) : res);
    };
    r.onerror = () => reject(codedError('file_read'));
    r.readAsDataURL(file);
  });
}

export interface UploadedFileInfo {
  id: string;
  filename: string;
  contentType: string;
  size: number;
}

/** Store one local file for a multipart form-data field via the base file service; metadata only. */
export async function uploadFormFile(file: File): Promise<UploadedFileInfo> {
  const contentBase64 = await fileToBase64(file);
  const res = await getBridge().rpc<{ item?: Partial<UploadedFileInfo> }>(
    'host.files.upload',
    {
      filename: file.name || 'file',
      mimeType: file.type || 'application/octet-stream',
      contentBase64,
      purpose: 'api-testing',
    },
    120000,
  );
  const item = res && typeof res === 'object' && res.item ? res.item : null;
  if (!item || !item.id) throw codedError('invalid_input', '文件上传失败，请重试。');
  return {
    id: String(item.id),
    filename: String(item.filename || file.name || 'file'),
    contentType: String(item.contentType || file.type || 'application/octet-stream'),
    size: Number(item.size) || 0,
  };
}

/**
 * Filename extensions the host download bridge accepts, with their MIME types (the host
 * rejects a mismatched pair with `download_filename_invalid`; no type means text/plain).
 */
const EXPORT_TYPES: [string, string[]][] = [
  ['text/csv', ['csv']],
  ['text/html', ['html', 'htm']],
  ['application/json', ['json', 'jsonl', 'ndjson']],
  ['text/plain', ['txt', 'log']],
];

function exportExtensionOf(filename: string): string {
  const dot = String(filename || '').toLowerCase().lastIndexOf('.');
  return dot < 0 ? '' : String(filename).slice(dot + 1).toLowerCase();
}

/** The worker's export response: identity plus the truncation report. */
export interface ExportResult {
  filename?: string;
  mimeType?: string;
  contentBase64?: string;
  truncated?: boolean;
  exported?: number;
  total?: number;
}

/**
 * Unified exit for export actions: hands `{filename, mimeType, contentBase64}` to the host.
 * The filename/MIME pair comes from the worker; here it is double-checked — a missing type is
 * recovered from the extension, a mismatched pair gets the canonical extension appended, so the
 * host cannot reject the download with a generic filename error. Returns the truncation report
 * so the caller can toast it (`exportTruncated`).
 */
export async function saveExport(res: ExportResult | null | undefined): Promise<ExportResult> {
  if (!res || typeof res.contentBase64 !== 'string') throw codedError('download_content_invalid');
  const givenName = String(res.filename || '').trim() || 'export';
  const declared = String(res.mimeType || '').split(';')[0].trim().toLowerCase();
  const mimeType = declared || (EXPORT_TYPES.find(([, exts]) => exts.includes(exportExtensionOf(givenName))) || ['text/plain'])[0];
  const allowed = (EXPORT_TYPES.find(([type]) => type === mimeType) || EXPORT_TYPES[EXPORT_TYPES.length - 1])[1];
  const filename = allowed.includes(exportExtensionOf(givenName)) ? givenName : `${givenName}.${allowed[0]}`;
  await getBridge().download({ filename, mimeType, contentBase64: res.contentBase64 });
  return res;
}

/* --- interop with the test-cases and requirements plugins --- */

export const CASES_PLUGIN_ID = 'com.wharttest.test-cases';
export const REQUIREMENTS_PLUGIN_ID = 'com.wharttest.requirements';

/** One probe per session; provider state changes require a reload, like the vanilla page. */
const _availableCache = new Map<string, Promise<Record<string, boolean>>>();

async function availableExports(pluginId: string): Promise<Record<string, boolean>> {
  let cached = _availableCache.get(pluginId);
  if (!cached) {
    cached = getBridge()
      .listAvailable(pluginId)
      .then((items) => {
        const out: Record<string, boolean> = {};
        for (const item of items || []) if (item && item.export) out[item.export] = item.available === true;
        return out;
      })
      .catch(() => ({}));
    _availableCache.set(pluginId, cached);
  }
  return cached;
}

export async function casesExportsAvailable(): Promise<{ list: boolean; get: boolean }> {
  const map = await availableExports(CASES_PLUGIN_ID);
  return { list: map['cases.list@1'] === true, get: map['cases.get@1'] === true };
}

/** Call the test-cases plugin's read exports (picker candidates / AI details). */
export async function pluginCasesCall(exportName: string, payload?: Record<string, unknown>): Promise<unknown> {
  return getBridge().pluginCall(CASES_PLUGIN_ID, exportName, payload);
}

/* --- requirement-side interop (delegated to the shared kit) --- */

let _reqInterop: RequirementInterop | null = null;
let _reqInteropBridge: object | null = null;

/** 换桥（测试替身 / 重连）时重建共享实例，缓存与断路器随实例一起重置。 */
function requirementInterop(): RequirementInterop | null {
  let bridge: object | null = null;
  try {
    bridge = getBridge();
  } catch {
    return null;
  }
  if (!_reqInterop || _reqInteropBridge !== bridge) {
    _reqInterop = createRequirementInterop(bridge as Parameters<typeof createRequirementInterop>[0]);
    _reqInteropBridge = bridge;
  }
  return _reqInterop;
}

/**
 * Requirement coordinates from the requirements plugin, resolved by the shared kit
 * (`@wharttest/plugin-frontend-kit` — one implementation for every plugin frontend):
 * batched by 200 ids with a page-session cache (misses included), permanent interop
 * errors trip a session breaker. Returns this request's coords view: unresolvable ids
 * (missing requirement / provider unavailable) read as null and the grouping falls back
 * to the case's requirement snapshot.
 */
export async function resolveRequirementCoords(requirementIds: string[]): Promise<Record<string, unknown>> {
  const ri = requirementInterop();
  if (!ri) return {};
  return ri.resolveCoords(requirementIds);
}

const EMPTY_NAME_MAPS: RequirementNameMaps = {
  documentNames: new Map(),
  moduleNames: new Map(),
};

let _nameMaps: Promise<RequirementNameMaps> | null = null;

/**
 * Current document / module names from the requirements catalog (`documents.list@1`, one
 * call via the shared kit — the display-name source of truth, id-only snapshots used to
 * render the raw `doc-…` id). Weak dependency: any failure degrades to empty maps; cached
 * for the page session, `resetInteropSession` drops it.
 */
export function loadRequirementNameMaps(): Promise<RequirementNameMaps> {
  if (!_nameMaps) {
    _nameMaps = (async () => {
      const ri = requirementInterop();
      if (!ri) return EMPTY_NAME_MAPS;
      try {
        // 目录不带版本参数：旧版本用例关联的文档也要能查名；不带活跃需求点（只要名称）。
        return catalogNameMaps(await ri.fetchCatalog());
      } catch {
        // 纯名称增强的弱依赖：失败退回空映射（组名按快照 / id 兜底），不影响坐标解析。
        return EMPTY_NAME_MAPS;
      }
    })();
  }
  return _nameMaps;
}

export function resetInteropSession(): void {
  _availableCache.clear();
  _nameMaps = null;
  _reqInterop = null;
  _reqInteropBridge = null;
}
