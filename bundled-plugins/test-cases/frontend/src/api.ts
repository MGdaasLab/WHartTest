/**
 * Thin wrapper around the plugin's bridge.js (window.PLUGIN_BRIDGE).
 * Preserves the same read/write/prepare API surface the vanilla frontend used.
 */
import type {
  Language, RequirementCandidate, RequirementDocCatalog,
  TreeReqIndexNode,
} from './types';
import { toCaseSteps } from './pages/test-cases/utils/steps';
import { buildRequirementTree } from './pages/test-cases/utils/tree';
import {
  createRequirementInterop,
  isPermanentInteropError,
  type RequirementInterop,
} from '@wharttest/plugin-frontend-kit';

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke(action: string, method: 'GET' | 'POST', payload?: Record<string, unknown>): Promise<unknown>;
  aiComplete(params: Record<string, unknown>): Promise<{ text?: string; callId?: string }>;
  cancelAiCalls(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }>;
  download(params: { filename: string; mimeType?: string; contentBase64: string }): Promise<void>;
  listAvailable(pluginId: string): Promise<{ export: string; available: boolean }[]>;
  pluginCall(pluginId: string, exportName: string, payload?: Record<string, unknown>): Promise<unknown>;
  navigateToPlugin(pluginId: string, query: Record<string, string>): Promise<unknown>;
  openChatSession(params: {
    sessionId: string;
    drawerOnly?: boolean;
  }): Promise<{ ok?: boolean; sessionId?: string; drawer?: boolean } | null>;
  reportHeight(height?: number): void;
  onTheme(cb: (s: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onContextChanged(cb: (ctx: Record<string, unknown>) => void): () => void;
  onSlot(cb: (slot: { w: number; h: number; size: string }) => void): () => void;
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
let _scope: 'current' | 'all' = 'all';
let _projectId = '';
let _canWrite = true;
let _readOnlyReasonKey = '';

export function updateScope(o: {
  lang?: Language; versionId?: string; scope?: 'current' | 'all'; projectId?: string;
  canWrite?: boolean; readOnlyReasonKey?: string; versionNames?: Record<string, string>;
}): void {
  if (o.lang) _lang = o.lang;
  if (o.versionId !== undefined) _versionId = o.versionId;
  if (o.scope) _scope = o.scope;
  if (o.projectId !== undefined) _projectId = o.projectId;
  if (o.canWrite !== undefined) _canWrite = o.canWrite;
  if (o.readOnlyReasonKey !== undefined) _readOnlyReasonKey = o.readOnlyReasonKey;
  if (o.versionNames !== undefined) _versionNames = o.versionNames;
}

export function getLang(): Language { return _lang; }
export function getCanWrite(): boolean { return _canWrite; }
export function getReadOnlyReasonKey(): string { return _readOnlyReasonKey; }

function compact(params?: Record<string, unknown>): Record<string, unknown> {
  if (!params) return {};
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue;
    out[k] = Array.isArray(v) ? v.join(',') : v;
  }
  return out;
}

function scopeParams(): Record<string, unknown> {
  return _scope === 'current' && _versionId ? { projectVersionId: _versionId } : {};
}

/** The version id the current scope pins ('' in the all-versions scope).
 * 在途 AI 任务用它钉住自己的版本：宿主版本范围在生成期间可能被切走，
 * 按实时作用域查询会查不到任务（弹窗被静默打回初始态）。 */
export function currentScopeVersionId(): string {
  return _scope === 'current' ? _versionId : '';
}

/** True when the host scope is the "all versions" view (picker rows carry version labels). */
export function isAllScope(): boolean {
  return _scope !== 'current' || !_versionId;
}

let _versionNames: Record<string, string> = {};

/** Display name of a project version id from the host context's versions list. */
export function getVersionName(id?: string): string {
  return (id && _versionNames[id]) || '';
}

/**
 * 版本标签（版本范围挑选口径）：只在「全部版本」范围下标注——每条候选数据是什么版本的就要
 * 标明；行自带的展示名优先，回退宿主版本映射，再回退原始 id；无版本回退 `noVersionText`。
 * 「当前版本」范围不标（语境已被版本切换器锁定）。
 */
export function pickerVersionLabel(
  item: { projectVersionId?: string; projectVersionName?: string },
  noVersionText: string,
): string {
  if (!isAllScope()) return '';
  return (
    item.projectVersionName
    || getVersionName(item.projectVersionId)
    || item.projectVersionId
    || noVersionText
  );
}

/** GET read — query params; array values comma-joined. */
export async function read(action: string, params?: Record<string, unknown>): Promise<unknown> {
  return getBridge().invoke(action, 'GET', compact({ ...scopeParams(), language: _lang, ...params }));
}

/** POST write — includes current version + language; throws read-only error if !canWrite. */
export async function write(action: string, payload?: Record<string, unknown>): Promise<unknown> {
  if (!_canWrite) throw codedError(_readOnlyReasonKey);
  return getBridge().invoke(action, 'POST', {
    language: _lang, ...(payload || {}), projectVersionId: _versionId,
  });
}

/** POST read-only prep (ai/prepare-*, ai/parse-*): always includes version when available.
 * 载荷显式携带 projectVersionId 时不再覆盖（一键同步按版本分组逐组建任务需要各自版本）。 */
export async function prepare(action: string, payload?: Record<string, unknown>): Promise<unknown> {
  const explicit = typeof payload?.projectVersionId === 'string' && payload.projectVersionId !== '';
  const extra = explicit ? {} : _versionId ? { projectVersionId: _versionId } : {};
  return getBridge().invoke(action, 'POST', { language: _lang, ...(payload || {}), ...(explicit ? {} : scopeParams()), ...extra });
}

/** 跨插件页面深链：参数随 host.context.navigation 交给目标插件页（host.navigate）。 */
export async function navigateToPlugin(
  pluginId: string,
  query: Record<string, string>,
): Promise<unknown> {
  return getBridge().navigateToPlugin(pluginId, query);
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

const SPECIFIC_CODES = new Set([
  'invalid_input', 'unsupported_file', 'file_too_large', 'parse_failed',
  'ai_output_invalid', 'version_not_empty', 'response_too_large',
]);

/** Map an error to a user-facing string using the copy's errorCodes table. */
export function resolveError(
  e: unknown,
  errorCodes: Record<string, string>,
  lang: Language,
): string {
  const code = errCode(e);
  const raw = errMsg(e).trim();
  // Host denial (no explicit code in older hosts)
  if (code === 'permission_denied' || code === 'plugin_readonly_in_project' || code === 'plugin_denied_by_project') return errorCodes[code] || raw;
  if (/^Missing permission:/i.test(raw)) return errorCodes['permission_denied'] || raw;
  if (raw.includes('在当前项目中仅允许只读访问')) return errorCodes['plugin_readonly_in_project'] || raw;
  if (raw.includes('未在当前项目中授权使用')) return errorCodes['plugin_denied_by_project'] || raw;
  const local = code && errorCodes[code] ? errorCodes[code] : '';
  const usable = raw && !/^request failed$/i.test(raw) && (lang !== 'en' || !/[\u3400-\u9fff]/.test(raw));
  if (SPECIFIC_CODES.has(code) && usable) return raw;
  return local || raw || errorCodes['unknown'] || raw;
}

/** Warning code (`truncated:20`, `duplicates:3`) → display text. */
export function resolveWarning(
  code: string,
  warnings: Record<string, string | ((arg: string) => string)>,
): string {
  const raw = String(code || '');
  const ci = raw.indexOf(':');
  const key = ci > 0 ? raw.slice(0, ci) : raw;
  const arg = ci > 0 ? raw.slice(ci + 1) : '';
  const entry = warnings[key];
  if (typeof entry === 'function') return entry(arg);
  return typeof entry === 'string' ? entry : raw;
}

/** Host AI failures keep their useful raw reason and point at model config when that is the cause. */
export function aiErrorMessage(
  e: unknown,
  copy: {
    errorCodes: Record<string, string>;
    aiModelConfigHint: string;
    aiFailedWith: (raw: string) => string;
  },
  lang: Language,
): string {
  const code = errCode(e);
  if (code === 'ai_output_invalid' || code === 'empty_ai_output') return resolveError(e, copy.errorCodes, lang);
  const raw = e instanceof Error ? e.message.trim()
    : e && typeof e === 'object' && 'message' in e ? String((e as { message: unknown }).message).trim() : '';
  if (/未配置|没有配置|默认.*模型|not[ _-]?configured|default model|api[ _-]?key|密钥/i.test(raw)) {
    return `${raw}${copy.aiModelConfigHint}`;
  }
  const informative = Boolean(raw) && !/^(INTERNAL_ERROR|request failed)$/i.test(raw);
  if (Boolean((e as { aiHost?: unknown } | null)?.aiHost) && informative) return copy.aiFailedWith(raw);
  return resolveError(e, copy.errorCodes, lang);
}

export function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => {
      const s = r.result;
      if (typeof s === 'string') resolve(s.split(',')[1] || '');
      else reject(codedError('read_failed'));
    };
    r.onerror = () => reject(codedError('read_failed'));
    r.readAsDataURL(file);
  });
}

/* --- Requirement picker (interop with requirements plugin) --- */

export const REQ_PLUGIN_ID = 'com.wharttest.requirements';
export const REQ_LIST_EXPORT = 'requirements.list@1';
const PAGE_LADDER = [50, 25, 10];
const MAX_ITEMS = 300;

let _reqAvailable: Promise<boolean> | null = null;

export function requirementsAvailable(): Promise<boolean> {
  if (!_reqAvailable) {
    _reqAvailable = getBridge().listAvailable(REQ_PLUGIN_ID)
      .then((items) => items.some((it) => it && it.export === REQ_LIST_EXPORT && it.available === true))
      .catch(() => false);
  }
  return _reqAvailable;
}

export function resetReqAvailable(): void { _reqAvailable = null; }

/* --- UI Automation plugin availability (「生成UI自动化」deep-link entry) --- */

export const UI_AUTOMATION_PLUGIN_ID = 'com.wharttest.ui-automation';
const UI_CASES_LIST_EXPORT = 'cases.list@1';

let _uiAutoAvailable: Promise<boolean> | null = null;

export function uiAutomationAvailable(): Promise<boolean> {
  if (!_uiAutoAvailable) {
    _uiAutoAvailable = getBridge().listAvailable(UI_AUTOMATION_PLUGIN_ID)
      .then((items) => items.some((it) => it && it.export === UI_CASES_LIST_EXPORT && it.available === true))
      .catch(() => false);
  }
  return _uiAutoAvailable;
}

export function resetUiAutomationAvailable(): void { _uiAutoAvailable = null; }

/* --- Requirement coordinates + catalog for the navigation tree (optional interop) ---
 * 需求侧互操作的共享实现收口在 @wharttest/plugin-frontend-kit：坐标（requirements.coords@1）
 * 与目录（documents.list@1）的会话探测 / 批量块 / 含 miss 缓存 / 永久错误断路都在那里，
 * 本文件只注入桥并保持既有导出名（页面与其余互操作通道不受影响）。 */

export const REQ_COORDS_EXPORT = 'requirements.coords@1';
/** Requirements-side acknowledgement: clear new / modified revision tags after generation. */
export const REQ_ACK_EXPORT = 'requirements.acknowledge_changes@1';
const ACK_CHUNK_SIZE = 200;

export interface RequirementCoords {
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
  /** Revision tag from Requirements Management ('new' | 'modified' | 'deleted' | ''). */
  changeTag?: string;
  archived?: boolean;
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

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

/** Resolve current requirement coordinates; failures only make the tree use snapshot coordinates. */
export async function resolveRequirementCoords(ids: string[]): Promise<void> {
  await requirementInterop()?.resolveCoords(ids);
}

/** 丢弃已解析的需求坐标缓存：收到 host.dataChanged 后调用，让下次刷新重拉最新
 * changeTag / 归档态与文档 / 模块归属（缓存里的旧值会一直盖住需求侧的变更）。 */
export function resetRequirementCoords(): void {
  requirementInterop()?.resetCoords();
}

export function getRequirementCoords(id: string): RequirementCoords | null {
  return requirementInterop()?.getCoords(id) || null;
}


/* --- Requirement documents + functional modules for the tree (optional interop) --- */

export const REQ_DOCS_EXPORT = 'documents.list@1';
const REQ_IDS_CHUNK_SIZE = 50;

/**
 * Documents and their functional modules from Requirements Management. The tree always shows
 * these even when a module has no linked test case yet; an unavailable provider returns an empty
 * catalog and the page falls back to grouping linked-requirement snapshots. Delegated to the
 * shared kit's `documents.list@1` loader（会话探测 + 永久错误断路在共享实现里）；调用失败
 * 照旧抛出，页面保持快照兜底路径。
 */
export async function fetchRequirementDocs(
  opts: { projectVersionId?: string } = {},
): Promise<RequirementDocCatalog[]> {
  return (
    (await requirementInterop()?.fetchCatalog({
      projectVersionId: opts.projectVersionId,
      withRequirements: true,
    })) || []
  );
}

async function readRequirementChunk(
  ids: string[],
  into: Map<string, RequirementCandidate>,
): Promise<void> {
  try {
    const res = await getBridge().pluginCall(REQ_PLUGIN_ID, REQ_LIST_EXPORT, {
      ids, page: 1, pageSize: ids.length,
    }) as {
      ok?: boolean;
      code?: string;
      message?: string;
      items?: Record<string, unknown>[];
    };
    if (res && res.ok === false) {
      throw codedError(res.code || 'requirement_get_failed', res.message);
    }
    for (const req of Array.isArray(res?.items) ? res.items : []) {
      if (!req || typeof req !== 'object') continue;
      const reqId = asText(req.id);
      if (!reqId) continue;
      into.set(reqId, {
        id: reqId,
        code: asText(req.code),
        title: asText(req.title),
        priority: asText(req.priority),
        moduleName: asText(req.moduleName),
        description: asText(req.description),
        documentId: asText(req.documentId),
        documentName: asText(req.documentName),
        docVersionId: asText(req.docVersionId),
        moduleId: asText(req.moduleId),
      });
    }
  } catch (e) {
    // A batch of long requirements can outrun the gateway's response cap: halve it and read again.
    const tooLarge = errCode(e) === 'plugin_interop_payload_too_large'
      || errMsg(e).includes('response_too_large');
    if (ids.length === 1 || !tooLarge) throw e;
    const mid = Math.ceil(ids.length / 2);
    await readRequirementChunk(ids.slice(0, mid), into);
    await readRequirementChunk(ids.slice(mid), into);
  }
}

/**
 * Current requirement snapshots for the changed requirements of a one-click sync, in the order
 * asked for; ids the provider no longer has are left out. Read in batches of 50 through
 * `requirements.list@1` (`ids`), one call at a time: a call per id tripped the gateway's read
 * rate window at 60 a minute and failed every sync past that.
 */
export async function fetchRequirementsByIds(ids: string[]): Promise<RequirementCandidate[]> {
  const unique = [...new Set(ids.map((id) => asText(id).trim()).filter(Boolean))];
  if (!unique.length) return [];
  const byId = new Map<string, RequirementCandidate>();
  for (let start = 0; start < unique.length; start += REQ_IDS_CHUNK_SIZE) {
    await readRequirementChunk(unique.slice(start, start + REQ_IDS_CHUNK_SIZE), byId);
  }
  return unique.map((id) => byId.get(id)).filter((item): item is RequirementCandidate => Boolean(item));
}

/** Clear the `changed` marks of synced requirements in the job's version; best-effort.
 * 显式钉住任务自己的版本：生成期间宿主版本范围可能被切走，按实时作用域注入会清错
 * 版本（或清不到）任务那个版本的变更标记——标记残留是「状态没同步」的另一种观感。 */
export async function acknowledgeRequirementChanges(
  ids: string[],
  projectVersionId?: string,
): Promise<void> {
  const unique = [...new Set(ids.map((id) => asText(id).trim()).filter(Boolean))];
  if (!unique.length) return;
  try {
    await getBridge().invoke('cases/ack-requirement-changes', 'POST', {
      language: _lang,
      requirementIds: unique,
      projectVersionId: projectVersionId || _versionId,
    });
  } catch {
    // The sync result stands; a failed acknowledgement only leaves the mark for another round.
  }
}

/**
 * Clear the revision tags (new / modified) of requirements whose cases were (re)generated, via
 * the Requirements plugin's acknowledge export (WHTEST-2228): the tag is a to-handle hint, and
 * generated cases mean handled. Best-effort — an unavailable provider just keeps the marks.
 */
export async function acknowledgeRequirementTags(ids: string[]): Promise<void> {
  const unique = [...new Set(ids.map((id) => asText(id).trim()).filter(Boolean))];
  if (!unique.length || !(await requirementInterop()?.coordsAvailable())) return;
  for (let start = 0; start < unique.length; start += ACK_CHUNK_SIZE) {
    try {
      await getBridge().pluginCall(REQ_PLUGIN_ID, REQ_ACK_EXPORT, {
        requirementIds: unique.slice(start, start + ACK_CHUNK_SIZE),
      });
    } catch {
      // A rejected / unavailable call ends the batch; the next generation retries the marks.
      return;
    }
  }
}

/* --- Requirement source excerpts for AI generate / improve (optional interop) --- */

export const REQ_SOURCE_EXPORT = 'requirements.source_text@1';
const SOURCE_CHUNK_SIZE = 50;
const SOURCE_MAX_CHARS = 3000;

interface RequirementSource {
  sourceText: string;
  sourceTitle: string;
  documentId: string;
}

const _sourceCache = new Map<string, RequirementSource | null>();
let _sourceUnavailable = false;

function sourceTitleOf(item: Record<string, unknown>): string {
  const documentName = asText(item.documentName);
  const sectionTitle = asText(item.sectionTitle);
  if (documentName && sectionTitle && sectionTitle !== documentName) return `${documentName} · ${sectionTitle}`;
  return documentName || sectionTitle;
}

async function fetchSourceChunk(ids: string[]): Promise<void> {
  const res = await getBridge().pluginCall(REQ_PLUGIN_ID, REQ_SOURCE_EXPORT, {
    requirementIds: ids,
    maxCharsPerRequirement: SOURCE_MAX_CHARS,
  }) as { ok?: boolean; code?: string; message?: string; items?: Record<string, unknown>[] };
  if (res && res.ok === false) {
    const e = new Error(res.message || res.code || 'source_text_failed') as Error & { code?: string };
    e.code = res.code || 'source_text_failed';
    throw e;
  }
  const seen = new Set<string>();
  for (const item of Array.isArray(res?.items) ? res.items : []) {
    const id = asText(item.requirementId);
    if (!id) continue;
    seen.add(id);
    const sourceText = asText(item.content);
    _sourceCache.set(id, sourceText ? {
      sourceText,
      sourceTitle: sourceTitleOf(item),
      documentId: asText(item.documentId),
    } : null);
  }
  // Missing rows are confirmed absent; cache that so retries do not repeat them.
  for (const id of ids) if (!seen.has(id)) _sourceCache.set(id, null);
}

/** Attach source excerpts when available. Any interop failure degrades to snapshot-only refs. */
export async function attachRequirementSources<T extends { id?: string }>(
  requirements: T[],
): Promise<T[]> {
  const ids = requirements.map((item) => asText(item.id)).filter(Boolean);
  if (!ids.length || _sourceUnavailable) return requirements;
  const pending = [...new Set(ids)].filter((id) => !_sourceCache.has(id));
  for (let start = 0; start < pending.length; start += SOURCE_CHUNK_SIZE) {
    try {
      await fetchSourceChunk(pending.slice(start, start + SOURCE_CHUNK_SIZE));
    } catch (e) {
      if (isPermanentInteropError(errCode(e))) _sourceUnavailable = true;
      break;
    }
  }
  return requirements.map((item) => {
    const cached = _sourceCache.get(asText(item.id));
    if (!cached) return item;
    const merged = { ...item, sourceText: cached.sourceText, sourceTitle: cached.sourceTitle } as T;
    if (cached.documentId) (merged as Record<string, unknown>).documentId = cached.documentId;
    return merged;
  });
}

/* --- Case change notices for linked plugins (best-effort interop) --- */

export const API_TESTING_PLUGIN_ID = 'com.wharttest.api-testing';
export const CASE_LINK_NOTIFY_EXPORT = 'links.notify_change@1';
/** Same per-call limit as the API Testing worker. */
const MAX_CASE_CHANGES = 200;

export interface CaseChangeNotice {
  id: string;
  change: 'deleted' | 'changed';
  fields?: string[];
  code?: string;
  title?: string;
  module?: string;
  priority?: string;
  status?: string;
}

let _caseLinkProbeProject = '';
let _caseLinkProbe: Promise<boolean> | null = null;
let _caseLinksUnavailable = false;

async function caseLinksAvailable(): Promise<boolean> {
  if (_caseLinksUnavailable) return false;
  if (_caseLinkProbeProject !== _projectId || !_caseLinkProbe) {
    _caseLinkProbeProject = _projectId;
    _caseLinkProbe = getBridge().listAvailable(API_TESTING_PLUGIN_ID)
      .then((items) => items.some((item) => (
        item && item.export === CASE_LINK_NOTIFY_EXPORT && item.available === true
      )))
      .catch(() => false);
  }
  return _caseLinkProbe;
}

function caseChangeItems(changes?: unknown): CaseChangeNotice[] {
  if (!Array.isArray(changes)) return [];
  const seen = new Set<string>();
  const out: CaseChangeNotice[] = [];
  for (const raw of changes) {
    const item = raw && typeof raw === 'object' ? raw as Record<string, unknown> : null;
    const id = asText(item?.id);
    const kind = asText(item?.change);
    if (!id || seen.has(id) || (kind !== 'changed' && kind !== 'deleted')) continue;
    seen.add(id);
    out.push({
      id, change: kind,
      fields: Array.isArray(item?.fields) ? item?.fields.map((v) => asText(v)).filter(Boolean) : undefined,
      code: asText(item?.code) || undefined,
      title: asText(item?.title) || undefined,
      module: asText(item?.module) || undefined,
      priority: asText(item?.priority) || undefined,
      status: asText(item?.status) || undefined,
    });
    if (out.length >= MAX_CASE_CHANGES) break;
  }
  return out;
}

/** Forward a worker caseChange notice once; never blocks or surfaces the linked plugin's failure. */
export async function notifyCaseChange(response: unknown): Promise<void> {
  const notice = response && typeof response === 'object'
    ? (response as { caseChange?: unknown }).caseChange
    : null;
  const changes = caseChangeItems(notice ? [notice] : []);
  if (changes.length) await notifyCaseChanges(changes);
}

/** Forward worker-generated caseChanges (AI tool writes) once after the job settles. */
export async function notifyCaseChanges(changes?: unknown): Promise<void> {
  const list = caseChangeItems(changes);
  if (!list.length || _caseLinksUnavailable) return;
  try {
    if (!(await caseLinksAvailable())) return;
    await getBridge().pluginCall(API_TESTING_PLUGIN_ID, CASE_LINK_NOTIFY_EXPORT, { changes: list });
  } catch {
    // A successful case save must not fail because its change mark could not be delivered.
  }
}

/** Deleted notices are made here because delete responses do not carry a caseChange object. */
export async function notifyCasesDeleted(ids: unknown): Promise<void> {
  const values = Array.isArray(ids) ? ids : [];
  const unique = [...new Set(values.map((v) => asText(v)).filter(Boolean))];
  if (unique.length) await notifyCaseChanges(unique.map((id) => ({ id, change: 'deleted' })));
}

export function resetCaseLinkProbe(): void {
  _caseLinkProbeProject = '';
  _caseLinkProbe = null;
  _caseLinksUnavailable = false;
}

/* --- Stored single-case AI improvements --- */

export interface StoredImproveSuggestion {
  key: string;
  field: string;
  reason: string;
  value: string | import('./types').CaseStep[];
}

export interface StoredImprove {
  suggestions: StoredImproveSuggestion[];
  summary: string;
  warnings: string[];
}

export const IMPROVE_FIELDS = ['title', 'priority', 'preconditions', 'steps', 'remark'] as const;
export type ImproveField = typeof IMPROVE_FIELDS[number];

function asLooseText(value: unknown): string {
  return typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
}

function asSteps(value: unknown): import('./types').CaseStep[] | string {
  if (!Array.isArray(value)) return asLooseText(value);
  return toCaseSteps(value);
}

/** Read suggestions stored for the current user; absence or a read failure behaves as no state. */
export async function loadStoredImprove(caseId: string): Promise<StoredImprove | null> {
  try {
    const res = await read('ai/improve-get', { caseId }) as { item?: Record<string, unknown> };
    const item = res?.item;
    const rawSuggestions = Array.isArray(item?.suggestions) ? item?.suggestions : [];
    const suggestions = rawSuggestions
      .map((raw, index): StoredImproveSuggestion | null => {
        const value = raw && typeof raw === 'object' ? raw as Record<string, unknown> : null;
        const field = asLooseText(value?.field).toLowerCase();
        if (!IMPROVE_FIELDS.includes(field as ImproveField)) return null;
        return {
          key: `${field}:${index}`,
          field,
          reason: asLooseText(value?.reason),
          value: asSteps(value?.value),
        };
      })
      .filter((item): item is StoredImproveSuggestion => Boolean(item));
    const summary = asLooseText(item?.summary);
    const warnings = (Array.isArray(item?.warnings) ? item?.warnings : [])
      .map((warning) => asLooseText(warning)).filter(Boolean);
    // A review that found no problems still remembers its closing summary (saved by
    // ai/improve-finish), so an empty suggestion list with a summary is real stored advice.
    if (!suggestions.length && !summary && !warnings.length) return null;
    return { suggestions, summary, warnings };
  } catch {
    return null;
  }
}

/** Persist suggestions before showing them; failure is reported by the caller but is not fatal. */
export async function saveStoredImprove(caseId: string, payload: {
  suggestions: { field: string; reason: string; value: string | import('./types').CaseStep[] }[];
  summary: string;
  warnings: string[];
}): Promise<void> {
  await prepare('ai/improve-save', { caseId, ...payload });
}

/** Content has changed after apply; an empty save clears the stored advice explicitly. */
export async function clearStoredImprove(caseId: string): Promise<void> {
  try {
    await saveStoredImprove(caseId, { suggestions: [], summary: '', warnings: [] });
  } catch { /* server will also clear it when case content changes. */ }
}

/** Mirror the prompt into the host AI chat so a model turn can be reviewed later. */
export function buildAiChatPrompt(prep: Record<string, unknown>, labels: {
  user: string; system: string;
}): string {
  const parts: string[] = [];
  const prompt = asLooseText(prep.prompt);
  if (prompt) parts.push(`【${labels.user}】\n${prompt}`);
  const systemPrompt = asLooseText(prep.systemPrompt);
  if (systemPrompt) parts.push(`【${labels.system}】\n${systemPrompt}`);
  const lead = asLooseText(prep.userMessage);
  if (lead) parts.push(lead);
  return parts.join('\n\n');
}

export interface PickerSession {
  keyword: string;
  /** Every requirement fetched so far, by id — the candidate source for picked ids. */
  items: Map<string, import('./types').RequirementCandidate>;
  /** The document → module → requirement tree with per-requirement case counts merged. */
  tree: import('./types').TreeDocNode[];
  total: number;
  fetched: number;
  capped: boolean;
  loading: boolean;
  error: string | null;
  sizeIdx: number;
  generation: number;
  versionId: string;
}

export function createPickerSession(opts?: { versionId?: string }): PickerSession {
  const o = opts || {};
  return {
    keyword: '', items: new Map(), tree: [], total: 0, fetched: 0, capped: false,
    loading: false, error: null, sizeIdx: 0,
    generation: 0,
    versionId: typeof o.versionId === 'string' ? o.versionId : '',
  };
}

/** 需求挑选的范围口径（版本范围挑选口径）：显式钉定版本（如编辑旧版本用例）优先；否则跟随宿主
 * 版本范围——「当前版本」带 projectVersionId 过滤，「全部版本」列全部版本的数据（行标版本）。 */
function pickerVersionParams(s: PickerSession): Record<string, unknown> {
  if (s.versionId) return { projectVersionId: s.versionId };
  return scopeParams();
}

function asPickerItems(raw: unknown): import('./types').RequirementCandidate[] {
  const out: import('./types').RequirementCandidate[] = [];
  for (const item of Array.isArray(raw) ? raw : []) {
    if (item && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string') {
      out.push(item as import('./types').RequirementCandidate);
    }
  }
  return out;
}

/** Requirement list page from Requirements Management; `response_too_large` walks the ladder down. */
async function fetchReqPage(s: PickerSession, gen: number, page: number, si: number): Promise<{
  items: import('./types').RequirementCandidate[];
  total: number;
} | null> {
  let sizeIdx = si;
  while (sizeIdx < PAGE_LADDER.length) {
    try {
      const res = await getBridge().pluginCall(REQ_PLUGIN_ID, REQ_LIST_EXPORT, {
        archived: false, page, pageSize: PAGE_LADDER[sizeIdx],
        keyword: s.keyword.trim() || undefined,
        ...pickerVersionParams(s),
      }) as { items?: import('./types').RequirementCandidate[]; total?: number };
      if (gen !== s.generation) return null;
      s.sizeIdx = sizeIdx;
      return { items: asPickerItems(res.items), total: Number(res.total) || 0 };
    } catch (e) {
      if (errMsg(e).includes('response_too_large') && sizeIdx + 1 < PAGE_LADDER.length) { sizeIdx++; continue; }
      throw e;
    }
  }
  return null;
}

/** Linked-case counts for the picker's version, from this plugin's own tree index (best-effort). */
async function fetchCaseCounts(projectVersionId: string): Promise<Map<string, number>> {
  const counts = new Map<string, number>();
  try {
    const res = await read('cases/list', {
      withTree: true, page: 1, pageSize: 1,
      // Generation writes into the picker's pinned version, so counts follow it even when the
      // page browses all versions; an empty value lets `read` apply the host's scope instead.
      projectVersionId: projectVersionId || undefined,
    }) as { tree?: { requirements?: { id?: unknown; count?: unknown }[] } };
    for (const node of Array.isArray(res?.tree?.requirements) ? res.tree.requirements : []) {
      const id = typeof node?.id === 'string' ? node.id : '';
      const count = Number(node?.count);
      if (id && Number.isFinite(count)) counts.set(id, count);
    }
  } catch {
    // A failed count lookup only hides the badges; picking and generation keep working.
  }
  return counts;
}

/**
 * Load the whole picker tree: documents/modules catalog, every requirement page up to the
 * `MAX_ITEMS` cap, and linked-case counts per requirement. Mutates `s`; the caller copies it
 * into component state around each await so the tree re-renders.
 */
export async function pickerLoadTree(
  s: PickerSession,
  keyword: string,
  labels: { noDocument: string; noModule: string },
): Promise<void> {
  s.keyword = keyword;
  s.generation += 1;
  const gen = s.generation;
  s.loading = true;
  s.error = null;
  s.items = new Map();
  s.tree = [];
  s.total = 0;
  s.fetched = 0;
  s.capped = false;

  const versionParams = pickerVersionParams(s);
  const pinnedVersion = typeof versionParams.projectVersionId === 'string'
    ? versionParams.projectVersionId
    : '';
  const docsPromise = fetchRequirementDocs(
    pinnedVersion ? { projectVersionId: pinnedVersion } : {},
  ).catch(() => [] as RequirementDocCatalog[]);
  const countsPromise = fetchCaseCounts(pinnedVersion);

  try {
    const collected: RequirementCandidate[] = [];
    let si = 0;
    for (let page = 1; ; page++) {
      const res = await fetchReqPage(s, gen, page, si);
      if (!res) return; // superseded by a newer load
      si = s.sizeIdx;
      for (const item of res.items) {
        if (!s.items.has(item.id)) { s.items.set(item.id, item); collected.push(item); s.fetched++; }
      }
      s.total = Math.max(s.total, res.total);
      if (s.fetched >= MAX_ITEMS) { s.capped = s.total > s.fetched; break; }
      if (s.fetched >= s.total) break;
      if (!res.items.length) break;
    }

    if (gen !== s.generation) return;
    const [docs, counts] = await Promise.all([docsPromise, countsPromise]);
    if (gen !== s.generation) return;
    // The picker offers generation targets of the pinned version only, and the candidates live
    // in `s.items` — the version-filtered requirements list. The catalog seeds every live point
    // of version-matched documents regardless of the row's own version (baseline rows kept by
    // cross-version doc updates, unbound rows, points beyond the fetch cap), and `applyPick`
    // silently drops a pick without its candidate — such a row would render but never check.
    // So the picker tree keeps only catalog points the list actually returned; the navigation
    // tree keeps its full seeding.
    const known = new Set(s.items.keys());
    const pickerDocs = docs.map((doc) => ({
      ...doc,
      modules: doc.modules.map((mod) => ({
        ...mod,
        // Always override: spreading `mod` would carry the unfiltered array through when every
        // point of the module drops (the `?.`-optional field), resurrecting dead rows.
        requirements: (mod.requirements || []).filter((point) => known.has(point.id)),
      })),
    }));
    s.tree = buildRequirementTree(
      collected.map((item): TreeReqIndexNode => ({
        id: item.id,
        code: item.code,
        title: item.title,
        documentId: item.documentId || '',
        documentName: item.documentName || '',
        moduleId: item.moduleId || '',
        moduleName: item.moduleName || '',
        count: counts.get(item.id) || 0,
        change: item.changeTag === 'deleted' ? 'deleted' : '',
        changeTag: item.changeTag || '',
      })),
      _lang,
      labels.noDocument,
      labels.noModule,
      pickerDocs,
    );
  } catch (e) {
    if (gen === s.generation) s.error = errMsg(e);
  } finally {
    if (gen === s.generation) s.loading = false;
  }
}

export async function downloadFile(filename: string, mime: string, base64: string): Promise<void> {
  await getBridge().download({ filename, mimeType: mime, contentBase64: base64 });
}

export async function aiComplete(params: Record<string, unknown>): Promise<{ text?: string }> {
  return getBridge().aiComplete(params);
}

export async function aiCancel(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }> {
  return getBridge().cancelAiCalls(callIds);
}
