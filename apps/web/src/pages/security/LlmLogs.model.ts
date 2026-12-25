import type { Language } from '../../host/i18n';

export type TimePreset = '24h' | '7d' | '30d' | 'all' | 'custom';
export type TrendGranularity = 'hour' | 'day';
export type DistMetric = 'tokens' | 'requests';
export type SortField =
  | 'ts'
  | 'model'
  | 'totalTokens'
  | 'durationMs'
  | 'ttftMs'
  | 'outputTps'
  | 'reasoning'
  | 'endpoint'
  | 'source'
  | 'actorProject'
  | 'stream'
  | 'status';
export type SortDirection = 'asc' | 'desc';

export type LlmLogColumnKey =
  | 'model'
  | 'reasoning'
  | 'endpoint'
  | 'source'
  | 'actorProject'
  | 'stream'
  | 'status'
  | 'tokens'
  | 'latency'
  | 'time';

export const ALL_LLM_LOG_COLUMNS: readonly LlmLogColumnKey[] = [
  'model',
  'reasoning',
  'endpoint',
  'source',
  'actorProject',
  'stream',
  'status',
  'tokens',
  'latency',
  'time',
] as const;

export const DEFAULT_VISIBLE_COLUMNS: readonly LlmLogColumnKey[] = [
  'model',
  'reasoning',
  'endpoint',
  'source',
  'actorProject',
  'stream',
  'status',
  'tokens',
  'latency',
  'time',
] as const;

export interface LlmLogItem {
  id: string;
  tenantId: string;
  ts: string;
  modelName: string;
  modelId: string;
  provider: string;
  reasoningLevel: string;
  endpoint: string;
  stream: boolean;
  source: string;
  actor: string;
  actorName: string;
  projectId: string;
  projectName: string;
  sessionId: string;
  replyId: string;
  agentName: string;
  status: 'ok' | 'error';
  finishReason: string;
  errorMessage: string;
  inputTokens: number;
  uncachedInputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  cacheHitRate: number;
  ttftMs: number | null;
  durationMs: number;
  outputTps: number;
}

export interface LlmLogsPageResponse {
  items: LlmLogItem[];
  total: number;
  page: number;
  pageSize: number;
  degraded: boolean;
}

export interface LlmDistBucket {
  key: string;
  label: string;
  requests: number;
  totalTokens: number;
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheHitRate: number;
  avgDurationMs: number;
}

export interface LlmTrendBucket {
  bucket: string;
  label: string;
  requests: number;
  inputTokens: number;
  uncachedInputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  totalTokens: number;
  cacheHitRate: number;
}

export interface LlmLogsAnalyticsResponse {
  summary: {
    totalRequests: number;
    okRequests: number;
    errorRequests: number;
    totalTokens: number;
    inputTokens: number;
    uncachedInputTokens: number;
    outputTokens: number;
    cacheReadTokens: number;
    cacheWriteTokens: number;
    cacheHitRate: number;
    avgDurationMs: number;
    avgTtftMs: number | null;
    avgOutputTps: number;
  };
  byModel: LlmDistBucket[];
  bySource: LlmDistBucket[];
  byProject: LlmDistBucket[];
  byEndpoint: LlmDistBucket[];
  trend: LlmTrendBucket[];
  granularity: TrendGranularity;
  filterOptions: {
    models: string[];
    sources: string[];
    projects: Array<{ id: string; name: string }>;
    reasoningLevels: string[];
    endpoints: string[];
  };
  degraded: boolean;
}

export interface LlmLogsFilters {
  preset: TimePreset;
  customStart: string;
  customEnd: string;
  granularity: TrendGranularity;
  model: string;
  source: string;
  projectId: string;
  reasoningLevel: string;
  stream: string;
  status: string;
  keyword: string;
}

export const INITIAL_LLM_LOGS_FILTERS: LlmLogsFilters = {
  preset: '24h',
  customStart: '',
  customEnd: '',
  granularity: 'hour',
  model: '',
  source: '',
  projectId: '',
  reasoningLevel: '',
  stream: '',
  status: '',
  keyword: '',
};

const COLUMNS_STORAGE_KEY = 'wharttest.llmlogs.columns.v1';

export function loadVisibleColumns(): LlmLogColumnKey[] {
  if (typeof window === 'undefined') return [...DEFAULT_VISIBLE_COLUMNS];
  try {
    const raw = window.localStorage.getItem(COLUMNS_STORAGE_KEY);
    if (!raw) return [...DEFAULT_VISIBLE_COLUMNS];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...DEFAULT_VISIBLE_COLUMNS];
    const valid = parsed.filter((k): k is LlmLogColumnKey =>
      (ALL_LLM_LOG_COLUMNS as readonly string[]).includes(String(k)),
    );
    return valid.length > 0 ? valid : [...DEFAULT_VISIBLE_COLUMNS];
  } catch {
    return [...DEFAULT_VISIBLE_COLUMNS];
  }
}

export function saveVisibleColumns(cols: readonly LlmLogColumnKey[]): void {
  if (typeof window === 'undefined') return;
  try {
    window.localStorage.setItem(COLUMNS_STORAGE_KEY, JSON.stringify(cols));
  } catch {
    /* ignore */
  }
}

/** 将时间预设或自定义本地日期换算成 UTC ISO 边界，供统计与分页列表共用。 */
export function resolveTimeRangeIso(
  preset: TimePreset,
  customStart: string,
  customEnd: string,
  nowMs = Date.now(),
): { start?: string; end?: string } {
  if (preset === 'all') return {};
  if (preset === 'custom') {
    let start: string | undefined;
    let end: string | undefined;
    if (customStart) {
      const d = new Date(`${customStart}T00:00:00`);
      if (!Number.isNaN(d.getTime())) start = d.toISOString();
    }
    if (customEnd) {
      const d = new Date(`${customEnd}T23:59:59.999`);
      if (!Number.isNaN(d.getTime())) end = d.toISOString();
    }
    return { start, end };
  }
  const hours = preset === '24h' ? 24 : preset === '7d' ? 24 * 7 : 24 * 30;
  return {
    start: new Date(nowMs - hours * 3600_000).toISOString(),
    end: new Date(nowMs).toISOString(),
  };
}

export function formatDurationSec(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms <= 0) return '-';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  return `${(ms / 1000).toFixed(2)}s`;
}

export function formatTokenShort(value: number): string {
  const n = Math.max(0, Number(value) || 0);
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString();
}

export function formatLogTimestamp(iso: string, dateFormat = 'YYYY/MM/DD'): string {
  if (!iso) return '-';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, '0');
  const y = String(dt.getFullYear());
  const m = pad(dt.getMonth() + 1);
  const d = pad(dt.getDate());
  const hh = pad(dt.getHours());
  const mm = pad(dt.getMinutes());
  const ss = pad(dt.getSeconds());
  const sep = dateFormat.includes('-') && !dateFormat.includes('/') ? '-' : '/';
  return `${y}${sep}${m}${sep}${d} ${hh}:${mm}:${ss}`;
}

export function formatReasoningEffort(raw: string, language: Language): string {
  const norm = (raw || '').trim().toLowerCase();
  if (!norm || norm === 'off' || norm === 'none') return '-';
  const map: Record<string, { zh: string; en: string }> = {
    minimal: { zh: 'Minimal', en: 'Minimal' },
    low: { zh: 'Low', en: 'Low' },
    medium: { zh: 'Medium', en: 'Medium' },
    high: { zh: 'High', en: 'High' },
    xhigh: { zh: 'XHigh', en: 'XHigh' },
    max: { zh: 'Max', en: 'Max' },
  };
  return map[norm]?.[language] ?? raw;
}

export function formatSourceLabel(raw: string, language: Language): string {
  const table: Record<string, { zh: string; en: string }> = {
    llm_chat: { zh: 'LLM 对话', en: 'LLM Chat' },
    // 旧版智能团队引擎的历史来源：与后端 _SOURCE_LABELS 同口径保留，存量日志不显示裸 key（WHTEST-978）。
    team_chat: { zh: '智能团队', en: 'Agent Team' },
    team_member: { zh: '团队成员', en: 'Team Member' },
    sop_step: { zh: '流程步骤', en: 'SOP Step' },
    sop_verifier: { zh: '步骤验收', en: 'SOP Verifier' },
    sop_reference: { zh: '流程参考', en: 'Workflow guide' },
    subagent: { zh: '子智能体', en: 'Subagent' },
    plugin_builder: { zh: '插件开发', en: 'Plugin Builder' },
    change_doc: { zh: '版本差异说明', en: 'Release Diff' },
    approval_judge: { zh: '审批判断', en: 'Approval Judge' },
    one_shot: { zh: '单次生成', en: 'One-shot' },
    title_summary: { zh: '标题摘要', en: 'Title Summary' },
    context_summary: { zh: '上下文压缩', en: 'Context Summary' },
    ai_call: { zh: 'AI 调用', en: 'AI Call' },
  };
  return table[raw]?.[language] ?? (raw || (language === 'en' ? 'AI Call' : 'AI 调用'));
}

export function buildFilterSearchParams(filters: LlmLogsFilters): URLSearchParams {
  const params = new URLSearchParams();
  const { start, end } = resolveTimeRangeIso(filters.preset, filters.customStart, filters.customEnd);
  if (start) params.set('start', start);
  if (end) params.set('end', end);
  if (filters.model) params.set('model', filters.model);
  if (filters.source) params.set('source', filters.source);
  if (filters.projectId) params.set('project_id', filters.projectId);
  if (filters.reasoningLevel) params.set('reasoning_level', filters.reasoningLevel);
  if (filters.stream) params.set('stream', filters.stream);
  if (filters.status) params.set('status', filters.status);
  if (filters.keyword.trim()) params.set('keyword', filters.keyword.trim());
  return params;
}
