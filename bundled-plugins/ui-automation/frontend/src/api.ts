/**
 * T2 bridge access and the plugin's read/write parameter conventions.
 *
 * Version scope matches the old core.js / ui-automation worker:
 * - current scope (host versionScope === 'current' with a selected version) sends projectVersionId;
 * - all-versions scope sends allVersions=1 for list/read actions;
 * - project-level reads never carry version params;
 * - writes always carry language and the selected projectVersionId.
 */
import type { Language, Artifact, SetupState } from './types';

interface PluginBridgeImpl {
  startHandshake(): void;
  rpc<T = unknown>(method: string, params?: Record<string, unknown>, timeoutMs?: number): Promise<T>;
  invoke<T = unknown>(
    action: string,
    method: 'GET' | 'POST',
    payload?: Record<string, unknown>,
    timeoutMs?: number,
  ): Promise<T>;
  aiComplete?(params: Record<string, unknown>): Promise<{ text?: string; callId?: string }>;
  cancelAiCalls?(callIds?: string[]): Promise<{ ok: boolean; cancelled: number }>;
  /** 转交对话执行（t-1122，宿主精确授权 host.openChat，host:read/write 不隐含）。 */
  openChat?(
    params: {
      prompt: string;
      autoSend?: boolean;
      nodeId?: string;
      title?: string;
      tools?: string[];
    },
    timeoutMs?: number,
  ): Promise<{ handoffId?: string }>;
  /** 转交成功后的会话聚焦（徽标回跳）；handoffId 由 openChat 响应返回。 */
  openChatSession?(handoffId: string, timeoutMs?: number): Promise<unknown>;
  download(params: { filename: string; mimeType?: string; contentBase64: string }): Promise<void>;
  listAvailable(pluginId?: string, timeoutMs?: number): Promise<{ pluginId?: string; export: string; available: boolean }[]>;
  pluginCall(pluginId: string, exportName: string, payload?: Record<string, unknown>, timeoutMs?: number): Promise<unknown>;
  reportHeight?(height?: number): void;
  onTheme(cb: (state: { dark: boolean; tokens: Record<string, string> | null }) => void): () => void;
  onContextChanged(cb: (context: Record<string, unknown>) => void): () => void;
  onSlot(cb: (slot: { slot?: string; w?: number; h?: number; size?: string }) => void): () => void;
  /** Host → plugin 单向弱通知（AI 写工具落库本插件数据）；丢件不补投。 */
  onDataChanged?(cb: (payload: Record<string, unknown>) => void): () => void;
  getContext(): Record<string, unknown> | null;
  utf8ToBase64?(text: string): string;
}

declare global {
  interface Window {
    PLUGIN_BRIDGE?: PluginBridgeImpl;
  }
}

export function getBridge(): PluginBridgeImpl {
  const bridge = window.PLUGIN_BRIDGE;
  if (!bridge) throw new Error('bridge not ready');
  return bridge;
}

/* ---------- Module-level host scope (synced by useHost before children query) ---------- */

let _lang: Language = 'zh';
let _versionId = '';
let _scope: 'current' | 'all' = 'all';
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
export function getProjectId(): string { return _projectId; }
export function getVersionId(): string { return _versionId; }
export function getScope(): 'current' | 'all' { return _scope; }
export function getCanWrite(): boolean { return _canWrite; }
export function getReadOnlyReasonKey(): string { return _readOnlyReasonKey; }
export function hasVersion(): boolean { return Boolean(_versionId); }
export function isCurrentScope(): boolean { return _scope === 'current' && Boolean(_versionId); }

export function compactParams(obj?: Record<string, unknown> | null): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj || {})) {
    if (v === undefined || v === null || v === '') continue;
    out[k] = v;
  }
  return out;
}

export function versionParams(extra: Record<string, unknown> = {}): Record<string, unknown> {
  const base = isCurrentScope() ? { projectVersionId: _versionId } : { allVersions: '1' };
  return compactParams({ ...base, ...extra });
}

/** Plugin-scoped GET (version-scoped lists / reads). */
export async function read<T = unknown>(action: string, params: Record<string, unknown> = {}): Promise<T> {
  return getBridge().invoke<T>(action, 'GET', versionParams(params));
}

/** Host/project-scoped GET (no version params): environments, nodes, artifacts, legacy data. */
export async function projectRead<T = unknown>(action: string, params: Record<string, unknown> = {}): Promise<T> {
  return getBridge().invoke<T>(action, 'GET', compactParams(params));
}

/** Plugin-scoped POST; always carries language and the selected projectVersionId. */
export async function write<T = unknown>(
  action: string,
  payload: Record<string, unknown> = {},
  timeoutMs = 90000,
): Promise<T> {
  const body: Record<string, unknown> = { ...payload, language: _lang };
  if (_versionId && !body.projectVersionId) body.projectVersionId = _versionId;
  return getBridge().invoke<T>(action, 'POST', body, timeoutMs);
}

/** Host/project-scoped POST (no automatic projectVersionId): setup-like or stored prefs. */
export async function projectWrite<T = unknown>(
  action: string,
  payload: Record<string, unknown> = {},
  timeoutMs = 90000,
): Promise<T> {
  return getBridge().invoke<T>(action, 'POST', { ...payload, language: _lang }, timeoutMs);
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

/** User-facing error text (old core.js errorMessage, with a small safe fallback for plain strings). */
export function errorMessage(err: unknown, lang: Language = _lang): string {
  if (!err) return lang === 'en' ? 'Operation failed' : '操作失败';
  if (typeof err === 'string') return err;
  if (err instanceof Error) return err.message || 'Error';
  if (typeof err === 'object') {
    const rec = err as { message?: unknown; code?: unknown };
    const msg = typeof rec.message === 'string' ? rec.message : '';
    if (msg) return msg;
    if (rec.code) return String(rec.code);
  }
  return 'Error';
}

/** Host dependency setup status (host.plugin.setup); optional host support returns idle. */
export async function setupStatus(timeoutMs = 15000): Promise<SetupState> {
  return getBridge().rpc<SetupState>('host.plugin.setup', {}, timeoutMs);
}

export async function retrySetup(timeoutMs = 30000): Promise<unknown> {
  return getBridge().rpc('host.plugin.retrySetup', {}, timeoutMs);
}

export async function downloadFile(filename: string, mimeType: string, contentBase64: string): Promise<void> {
  await getBridge().download({ filename, mimeType, contentBase64 });
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const text = String(reader.result || '');
      const idx = text.indexOf(',');
      resolve(idx >= 0 ? text.slice(idx + 1) : text);
    };
    reader.onerror = () => reject(codedError('file_read', '读取文件失败'));
    reader.readAsDataURL(file);
  });
}

/** 经宿主桥把文件持久化到基座文件服务（host.files.upload）。 */
export async function uploadPluginFile(file: File, purpose?: string): Promise<{
  id: string;
  filename: string;
  contentType: string;
  size: number;
}> {
  const contentBase64 = await fileToBase64(file);
  const params: Record<string, unknown> = {
    filename: file.name || 'file',
    mimeType: file.type || 'application/octet-stream',
    contentBase64,
  };
  if (purpose) params.purpose = purpose;
  const res = await getBridge().rpc<{
    ok?: boolean;
    item?: { id?: string; filename?: string; contentType?: string; size?: number };
  }>(
    'host.files.upload',
    params,
    120000,
  );
  const item = res && typeof res === 'object' ? res.item : undefined;
  if (!item || !item.id) throw codedError('invalid_input', '文件上传失败，请重试');
  return {
    id: String(item.id),
    filename: String(item.filename || file.name || 'file'),
    contentType: String(item.contentType || file.type || 'application/octet-stream'),
    size: Number(item.size) || file.size,
  };
}

/** 经宿主桥删除当前用户自己上传到基座文件服务的文件（host.files.delete）。 */
export async function deletePluginFile(fileId: string): Promise<void> {
  const res = await getBridge().rpc<{ ok?: boolean; deleted?: boolean }>(
    'host.files.delete',
    { fileId },
    30000,
  );
  if (res && typeof res === 'object' && res.ok === false) {
    throw codedError('invalid_input', '文件删除失败');
  }
}

/* ---------- 转交对话执行（host.openChat / host.openChatSession，t-1122） ---------- */

/**
 * 把指令转交宿主对话（快捷对话抽屉承接，无人承接回退完整对话页自动发送）。
 * 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实抛错，调用方不本地兜底。
 */
export async function openChat(
  prompt: string,
  autoSend = true,
  options?: { nodeId?: string; title?: string; tools?: string[]; ref?: string },
): Promise<{ handoffId?: string }> {
  const bridge = getBridge();
  if (typeof bridge.openChat !== 'function') {
    throw codedError('chat_bridge_missing', '当前宿主不支持转交对话（host.openChat）。');
  }
  const payload: {
    prompt: string;
    autoSend?: boolean;
    nodeId?: string;
    title?: string;
    tools?: string[];
    ref?: string;
  } = { prompt, autoSend };
  const cleanNodeId = options?.nodeId?.trim();
  if (cleanNodeId) payload.nodeId = cleanNodeId;
  const cleanTitle = options?.title?.trim();
  if (cleanTitle) payload.title = cleanTitle;
  if (Array.isArray(options?.tools) && options.tools.length) payload.tools = options.tools;
  const cleanRef = options?.ref?.trim();
  if (cleanRef) payload.ref = cleanRef;
  return bridge.openChat(payload);
}

/** 转交成功后的跳转入口：按 handoffId 聚焦承接的会话（宿主未支持时抛可读错误）。 */
export async function openChatSession(handoffId: string): Promise<unknown> {
  const bridge = getBridge();
  if (typeof bridge.openChatSession !== 'function') {
    throw codedError('chat_bridge_missing', '当前宿主不支持会话聚焦（host.openChatSession）。');
  }
  return bridge.openChatSession(handoffId);
}

/* ---------- 页面 AI 任务「进行中」占位（ai/page-runs，与需求插件同语义） ---------- */

export interface PageRunRow {
  kind: string;
  runKey: string;
  status: string;
  progress: Record<string, unknown> | null;
  startedAt: string;
  updatedAt: string;
}

export interface PageRunSaveResult {
  ok?: boolean;
  /** acquire=true 时的原子占位结果：busy 即同范围已有存活占位。 */
  busy?: boolean;
  created?: boolean;
  run?: PageRunRow;
}

/** 按发起人列出占位（serverNow 与 updatedAt 同一时钟，页面只比差值判活）。 */
export async function pageRuns(kind: string): Promise<{ runs: PageRunRow[]; serverNow: string }> {
  const res = await projectRead<{ runs?: PageRunRow[]; serverNow?: string }>('ai/page-runs', { kind });
  return { runs: Array.isArray(res?.runs) ? res.runs : [], serverNow: String(res?.serverNow || '') };
}

/** 占位续租 / 转交占位创建 / acquire 原子占位（busy 即对方已抢先）。 */
export async function savePageRun(payload: {
  kind: string;
  runKey: string;
  progress?: Record<string, unknown>;
  acquire?: boolean;
  adoptHandoff?: boolean;
}): Promise<PageRunSaveResult> {
  return projectWrite<PageRunSaveResult>('ai/page-run-save', payload);
}

/** 收尾删行（缺失键按已删处理）。 */
export async function deletePageRun(kind: string, runKey: string): Promise<void> {
  await projectWrite('ai/page-run-delete', { kind, runKey });
}

export function utf8ToBase64(text: string): string {
  const bridge = getBridge();
  if (typeof bridge.utf8ToBase64 === 'function') return bridge.utf8ToBase64(text);
  const bytes = new TextEncoder().encode(String(text ?? ''));
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return window.btoa(binary);
}

/* ---------- Artifacts (screenshots / traces) ---------- */

export async function artifactGet(artifactId: string): Promise<Artifact> {
  return projectRead<Artifact>('artifacts/get', { artifactId });
}

/** Fetch one artifact and turn it into an inline data URL (small screenshots; large traces are chunked). */
export async function artifactDataUrl(artifactId: string): Promise<string> {
  const res = await artifactGet(artifactId);
  if (typeof res?.dataBase64 !== 'string') {
    throw codedError('artifact_too_large', '产物过大，无法一次性加载。');
  }
  const mime = res.mimeType || 'image/jpeg';
  return 'data:' + mime + ';base64,' + res.dataBase64;
}
