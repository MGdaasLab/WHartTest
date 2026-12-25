import { ApiError, api } from '../../lib/api';
import type { Language } from '../../host/ThemeProvider';
import { formatDateTime } from '../settings/panes/appearance/Appearance.support';
import type { TableSortDir } from '../../components/table';

/** 操作日志条目（对应 GET /api/v1/security/oplogs 的 items[]，camelCase）。 */
export interface OperationLogItem {
  id: string;
  tenantId: string;
  actor: string;
  actorName: string;
  module: string;
  action: string;
  path: string;
  status: 'success' | 'failure' | string;
  statusCode: number | null;
  ip: string;
  userAgent: string;
  traceId: string;
  detail: string;
  ts: string;
}

/**
 * 结果不是来自 PostgreSQL 的原因：
 * - postgresql_unavailable：数据库连不上或处于退避窗口，结果来自内存缓冲（可能不完整）；
 * - query_timeout / query_failed：这一次查询被取消或拒绝，结果为空（只影响本次读取，写入不受影响）。
 */
export type DegradedReason = 'postgresql_unavailable' | 'query_timeout' | 'query_failed';

export interface OperationLogPage {
  items: OperationLogItem[];
  total: number;
  page: number;
  pageSize: number;
  degraded?: boolean;
  degradedReason?: DegradedReason;
}

export type StatusFilter = '' | 'success' | 'failure';
export type OperationLogSortKey = 'ts' | 'actor' | 'module' | 'action' | 'status' | 'ip';
export type OperationLogSortDir = TableSortDir;

export interface OperationLogQuery {
  keyword: string;
  module: string;
  status: StatusFilter;
  /** ISO 字符串（本地时区转 UTC 后下发），空串表示不限。 */
  start: string;
  end: string;
  sortBy?: OperationLogSortKey;
  sortDir?: OperationLogSortDir;
  page: number;
  pageSize: number;
}

/** 模块 key（与后端 derive_module 的语言无关清单一致）→ 双语展示名。 */
export const OPERATION_MODULES: ReadonlyArray<{ value: string; zh: string; en: string }> = [
  { value: 'auth', zh: '认证', en: 'Auth' },
  { value: 'identity', zh: '用户与组织', en: 'Identity' },
  { value: 'projects', zh: '项目', en: 'Projects' },
  { value: 'ai', zh: 'AI', en: 'AI' },
  { value: 'chat', zh: '对话', en: 'Chat' },
  { value: 'plugins', zh: '插件', en: 'Plugins' },
  { value: 'notifications', zh: '通知', en: 'Notifications' },
  { value: 'nodes', zh: '执行节点', en: 'Nodes' },
  { value: 'approvals', zh: '审批', en: 'Approvals' },
  { value: 'audit', zh: '审计', en: 'Audit' },
  { value: 'security', zh: '安全', en: 'Security' },
  { value: 'system', zh: '系统', en: 'System' },
  { value: 'composition', zh: '界面装配', en: 'Composition' },
  { value: 'platform', zh: '平台', en: 'Platform' },
];

export function operationModuleLabel(module: string, language: Language): string {
  const found = OPERATION_MODULES.find((item) => item.value === module);
  return found ? found[language] : module;
}

function appendFilters(params: URLSearchParams, query: Omit<OperationLogQuery, 'page' | 'pageSize'>): void {
  if (query.keyword.trim()) params.set('keyword', query.keyword.trim());
  if (query.module) params.set('module', query.module);
  if (query.status) params.set('status', query.status);
  if (query.start) params.set('start', query.start);
  if (query.end) params.set('end', query.end);
}

function buildQuery(query: OperationLogQuery): string {
  const params = new URLSearchParams();
  appendFilters(params, query);
  if (query.sortBy) params.set('sort_by', query.sortBy);
  if (query.sortDir) params.set('sort_dir', query.sortDir);
  params.set('page', String(query.page));
  params.set('page_size', String(query.pageSize));
  return params.toString();
}

export function fetchOperationLogs(query: OperationLogQuery, signal?: AbortSignal): Promise<OperationLogPage> {
  return api.request<OperationLogPage>(`/api/v1/security/oplogs?${buildQuery(query)}`, { signal });
}

const OPLOG_ERROR_COPY: Record<
  Language,
  { codes: Record<string, string>; status403: string; network: string; fallback: string; exportFailed: (status: number) => string }
> = {
  zh: {
    codes: {
      permission_denied: '当前账号没有查看操作日志的权限，请联系平台管理员。',
      oplog_backend_unavailable: '操作日志数据库暂不可用，导出已中止，以免生成不完整的审计文件。',
      oplog_query_failed: '查询超时或被拒绝，导出已中止；请缩小时间范围或关键词后重试。',
    },
    status403: '当前账号没有查看操作日志的权限，请联系平台管理员。',
    network: '网络异常，请检查连接后重试。',
    fallback: '请求失败，请稍后重试。',
    exportFailed: (status) => `导出失败（HTTP ${status}）`,
  },
  en: {
    codes: {
      permission_denied: 'You do not have permission to view operation logs.',
      oplog_backend_unavailable: 'The operation log database is unavailable. Export was stopped to avoid an incomplete audit file.',
      oplog_query_failed: 'The query timed out or was rejected. Export was stopped; narrow the time range or keyword and try again.',
    },
    status403: 'You do not have permission to view operation logs.',
    network: 'Network error. Check your connection and try again.',
    fallback: 'Request failed. Please try again later.',
    exportFailed: (status) => `Export failed (HTTP ${status})`,
  },
};

export interface ReadableError {
  status: number;
  message: string;
}

/** 服务端给出的可展示错误文案；响应体是 HTML 错误页或一大段非结构化文本时视为没有。 */
function serverMessage(error: ApiError): string | null {
  const payload: unknown = error.payload;
  // 结构化错误（{code, message}）：message 是后端有意写给用户看的。
  if (payload && typeof payload === 'object') return error.message || null;
  const text = typeof payload === 'string' ? payload.trim() : '';
  // 纯文本响应只在短且不含标记时采用——反向代理的 HTML 错误页整段塞进横幅毫无可读性。
  if (text && text.length <= 120 && !/<(html|!doctype|head|body)\b/i.test(text)) return text;
  return null;
}

/** 把接口错误映射为本地双语文案，优先按后端稳定 error.code 匹配。 */
export function describeOplogError(error: unknown, language: Language = 'zh'): ReadableError {
  const copy = OPLOG_ERROR_COPY[language];
  if (error instanceof ApiError) {
    if (error.code && copy.codes[error.code]) {
      return { status: error.status, message: copy.codes[error.code] };
    }
    if (error.status === 403) {
      return { status: 403, message: copy.status403 };
    }
    return { status: error.status, message: serverMessage(error) ?? copy.fallback };
  }
  if (error instanceof TypeError) {
    return { status: 0, message: copy.network };
  }
  const message = error instanceof Error ? error.message : copy.fallback;
  return { status: 0, message };
}

/** 导出操作日志 CSV：沿用列表页当前筛选，表头跟随界面语言，时间列按查看者时区换算。 */
export async function downloadOperationLogsCsv(
  query: Omit<OperationLogQuery, 'page' | 'pageSize'>,
  language: Language = 'zh',
): Promise<string> {
  const params = new URLSearchParams();
  appendFilters(params, query);
  params.set('lang', language);
  // getTimezoneOffset() 是"本地时间比 UTC 慢多少分钟"，偏移量取反；东八区即 480。
  params.set('tz_offset_minutes', String(-new Date().getTimezoneOffset()));
  const response = await api.fetch(`/api/v1/security/oplogs/export?${params.toString()}`, {
    headers: { Accept: 'text/csv' },
  });
  if (!response.ok) {
    // 失败时后端返回 JSON 错误（如 503 oplog_backend_unavailable）：优先映射稳定 code，
    // 其次展示服务端 message，最后才回落到通用的 "导出失败（HTTP n）"。
    const body = (await response.json().catch(() => null)) as
      | { code?: unknown; message?: unknown }
      | null;
    const code = typeof body?.code === 'string' ? body.code : '';
    const copy = OPLOG_ERROR_COPY[language];
    const message =
      (code && copy.codes[code]) ||
      (typeof body?.message === 'string' && body.message) ||
      copy.exportFailed(response.status);
    throw new ApiError(message, response.status, undefined, code || undefined);
  }
  const blob = await response.blob();
  const disposition = response.headers.get('content-disposition') || '';
  const matched = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = matched?.[1] || 'wharttest-operation-logs.csv';
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  // 立即 revoke 在部分浏览器（Firefox、iOS Safari）会让下载拿不到 Blob：等下一轮任务再释放。
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

/** 被合并的匿名事件在 detail 里带 repeated 次数；解析失败或没有则返回 null。 */
export function repeatedCount(detail: string): number | null {
  if (!detail || detail[0] !== '{') return null;
  try {
    const parsed: unknown = JSON.parse(detail);
    const repeated = (parsed as { repeated?: unknown } | null)?.repeated;
    return typeof repeated === 'number' && repeated > 0 ? repeated : null;
  } catch {
    return null;
  }
}

/** 操作时间：ISO → 按外观设置的 dateFormat 渲染（格式不含时刻时自动补 HH:mm）。 */
export function formatOperationTs(iso: string, dateFormat = ''): string {
  return formatByPreference(iso, ensureTimeTokens(dateFormat || 'MM-DD HH:mm', 'HH:mm'));
}

/** 操作时间全量：ISO → 按 dateFormat 渲染（格式不含时刻时自动补 HH:mm:ss，支持秒）。 */
export function formatOperationTsFull(iso: string, dateFormat = ''): string {
  return formatByPreference(iso, ensureTimeTokens(dateFormat || 'YYYY-MM-DD HH:mm:ss', 'HH:mm:ss'));
}

/**
 * 操作日志必须能定位到"什么时候"，但外观设置的日期格式（如 YYYY-MM-DD）可能不含时刻：
 * 沿用用户的日期顺序，仅在缺时间 token 时补上时分（秒）。
 */
function ensureTimeTokens(format: string, timeTokens: string): string {
  return /HH|hh|mm/.test(format) ? format : `${format} ${timeTokens}`;
}

/** 共享的 formatDateTime 不认秒；先占位再替换，避免把 "ss" 原样显示成 15:37:ss。 */
const SECOND_MARKER = '\u0001';

function formatByPreference(iso: string, format: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const rendered = formatDateTime(format.split('ss').join(SECOND_MARKER), date);
  return rendered
    .split(SECOND_MARKER)
    .join(String(date.getSeconds()).padStart(2, '0'));
}

/**
 * datetime-local 输入值（本地时区）→ UTC ISO 字符串；空值返回空串。
 * 输入只到分钟：作为"结束时间"时要包含所选的这一整分钟（`endOfMinute`），而不是把它切掉。
 */
export function localInputToIso(value: string, options: { endOfMinute?: boolean } = {}): string {
  if (!value) return '';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  if (options.endOfMinute && value.length === 16) date.setSeconds(59, 999);
  return date.toISOString();
}
