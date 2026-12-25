import { ApiError, api, apiRequest } from '../../lib/api';
import type { Language } from '../../host/i18n';
import {
  buildFilterSearchParams,
  type LlmLogsAnalyticsResponse,
  type LlmLogsFilters,
  type LlmLogsPageResponse,
  type SortDirection,
  type SortField,
} from './LlmLogs.model';

export * from './LlmLogs.model';

export async function fetchLlmLogsAnalytics(
  filters: LlmLogsFilters,
  signal?: AbortSignal,
): Promise<LlmLogsAnalyticsResponse> {
  const params = buildFilterSearchParams(filters);
  params.set('granularity', filters.granularity);
  params.set('tz_offset_minutes', String(-new Date().getTimezoneOffset()));
  return apiRequest<LlmLogsAnalyticsResponse>(
    `/api/v1/security/llm-logs/analytics?${params.toString()}`,
    { signal },
  );
}

export async function fetchLlmLogs(
  filters: LlmLogsFilters,
  options: {
    page: number;
    pageSize: number;
    sortBy: SortField;
    sortDir: SortDirection;
  },
  signal?: AbortSignal,
): Promise<LlmLogsPageResponse> {
  const params = buildFilterSearchParams(filters);
  params.set('page', String(options.page));
  params.set('page_size', String(options.pageSize));
  params.set('sort_by', options.sortBy);
  params.set('sort_dir', options.sortDir);
  return apiRequest<LlmLogsPageResponse>(`/api/v1/security/llm-logs?${params.toString()}`, {
    signal,
  });
}

/** 导出失败文案：与操作日志导出同一套映射规则（稳定 code 优先，其次服务端 message，最后通用回落）。 */
const LLM_EXPORT_ERROR_COPY: Record<
  Language,
  { codes: Record<string, string>; exportFailed: (status: number) => string }
> = {
  zh: {
    codes: {
      permission_denied: '当前账号没有查看模型请求日志的权限，请联系平台管理员。',
    },
    exportFailed: (status) => `导出失败（HTTP ${status}）`,
  },
  en: {
    codes: {
      permission_denied: 'You do not have permission to view model request logs.',
    },
    exportFailed: (status) => `Export failed (HTTP ${status})`,
  },
};

export async function downloadLlmLogsCsv(
  filters: LlmLogsFilters,
  language: Language,
): Promise<string> {
  const params = buildFilterSearchParams(filters);
  params.set('lang', language);
  params.set('tz_offset_minutes', String(-new Date().getTimezoneOffset()));
  // 统一走 api.fetch：自动带鉴权、401 清会话回登录，与操作日志导出一致（AGENTS.md §9 不裸调 fetch）。
  const resp = await api.fetch(`/api/v1/security/llm-logs/export?${params.toString()}`, {
    headers: { Accept: 'text/csv' },
  });
  if (!resp.ok) {
    // 失败时后端返回 JSON 错误：优先映射稳定 code，其次展示服务端 message，最后才回落通用文案。
    const body = (await resp.json().catch(() => null)) as
      | { code?: unknown; message?: unknown }
      | null;
    const code = typeof body?.code === 'string' ? body.code : '';
    const copy = LLM_EXPORT_ERROR_COPY[language];
    const message =
      (code && copy.codes[code]) ||
      (typeof body?.message === 'string' && body.message) ||
      copy.exportFailed(resp.status);
    throw new ApiError(message, resp.status, undefined, code || undefined);
  }
  const blob = await resp.blob();
  const filename = 'wharttest-llm-request-logs.csv';
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}
