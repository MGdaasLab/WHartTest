/**
 * 存储与数据接口封装（settings-storage，契约 settings.storage@1）。
 *
 * 全部走 lib/api 的统一封装（自动带 Bearer、401 回登录、非 2xx 抛 ApiError）；
 * 这里只做路径拼装、响应归一化与 CSV 下载。后端字段见
 * apps/server/src/wharttest_server/app.py（/api/health、/api/v1/system/*）。
 */
import { ApiError, api } from '../../../../lib/api';
import { CAP, type CapabilityPoint } from '../../../../host/capabilities';
import type { Language } from '../../../../host/ThemeProvider';
import { dataStorageCopy } from './DataStorage.copy';

/** 后端持久化后端取值：memory / postgresql / postgresql-unavailable。 */
export type StorageBackend = 'memory' | 'postgresql' | 'postgresql-unavailable' | 'unknown';

export interface HealthInfo {
  status: string;
  version: string;
  persistenceEnabled: boolean;
  databaseBackend: StorageBackend;
  dbPath: string | null;
}

/** 安全 · 操作日志自己的后端状态（独立于 L1 快照持久化）：PG 故障期间日志先进内存缓冲。 */
export interface OperationLogStatus {
  backend: 'postgresql' | 'memory';
  buffered: number;
  degraded: boolean;
  retentionDays: number;
}

export interface DatabaseStatus {
  enabled: boolean;
  backend: StorageBackend;
  dbPath: string | null;
  tableCounts: Record<string, number>;
  operationLog: OperationLogStatus | null;
}

export interface RetentionValues {
  artifactRetentionDays: number;
  auditRetentionDays: number;
  sessionTtlHours: number;
}

/** 表单草稿（输入框原始字符串，提交前再校验）。 */
export interface RetentionDraft {
  artifactRetentionDays: string;
  auditRetentionDays: string;
  sessionTtlHours: string;
}

export interface SystemConfig {
  dataDirectory: string;
  autoBackup: string;
  version: string;
  retention: RetentionValues | null;
}

export type ExportKind = 'users' | 'organizations' | 'audit';

export interface ExportTarget {
  kind: ExportKind;
  label: string;
  labelEn: string;
}

export const EXPORT_TARGETS: ExportTarget[] = [
  { kind: 'users', label: '用户管理 CSV', labelEn: 'Users CSV' },
  { kind: 'organizations', label: '组织架构 CSV', labelEn: 'Organizations CSV' },
  { kind: 'audit', label: '审计日志 CSV', labelEn: 'Audit logs CSV' },
];

const EXPORT_PATHS: Record<ExportKind, { path: string; fallback: string }> = {
  users: { path: '/api/v1/users/export', fallback: 'wharttest-users.csv' },
  organizations: { path: '/api/v1/organizations/export', fallback: 'wharttest-organizations.csv' },
  audit: { path: '/api/v1/audit/export', fallback: 'wharttest-audit-logs.csv' },
};

/**
 * 各导出入口的能力位（docs/PERMISSION-ACTIONS.md §2 / §5）：成员与组织导出是独立点；
 * 审计日志不单设导出点，随查看点 audit.view。
 */
export const EXPORT_CAPABILITY: Record<ExportKind, CapabilityPoint> = {
  users: CAP.user.export,
  organizations: CAP.org.export,
  audit: CAP.audit.view,
};

const BACKENDS = ['memory', 'postgresql', 'postgresql-unavailable'] as const;

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function asNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function asBackend(value: unknown): StorageBackend {
  const raw = asString(value).toLowerCase();
  return (BACKENDS as readonly string[]).includes(raw) ? (raw as StorageBackend) : 'unknown';
}

function asPath(value: unknown): string | null {
  const raw = asString(value).trim();
  return raw ? raw : null;
}

export function normalizeHealth(raw: unknown): HealthInfo {
  const body = asRecord(raw);
  return {
    status: asString(body.status, 'unknown'),
    version: asString(body.version, '—'),
    persistenceEnabled: body.persistenceEnabled === true,
    databaseBackend: asBackend(body.databaseBackend),
    dbPath: asPath(body.dbPath),
  };
}

function normalizeOperationLog(raw: unknown): OperationLogStatus | null {
  const body = asRecord(raw);
  const backend = asString(body.backend);
  if (backend !== 'postgresql' && backend !== 'memory') return null;
  return {
    backend,
    buffered: asNumber(body.buffered) ?? 0,
    degraded: body.degraded === true,
    retentionDays: asNumber(body.retentionDays) ?? 0,
  };
}

export function normalizeDatabaseStatus(raw: unknown): DatabaseStatus {
  const body = asRecord(raw);
  const counts: Record<string, number> = {};
  for (const [key, value] of Object.entries(asRecord(body.tableCounts))) {
    const count = asNumber(value);
    if (count !== null && count >= 0) counts[key] = count;
  }
  return {
    enabled: body.enabled === true,
    backend: asBackend(body.backend),
    dbPath: asPath(body.dbPath),
    tableCounts: counts,
    operationLog: normalizeOperationLog(body.operationLog),
  };
}

function normalizeRetention(body: Record<string, unknown>): RetentionValues | null {
  const artifact = asNumber(body.artifactRetentionDays);
  const audit = asNumber(body.auditRetentionDays);
  const session = asNumber(body.sessionTtlHours);
  if (artifact === null || audit === null || session === null) return null;
  return { artifactRetentionDays: artifact, auditRetentionDays: audit, sessionTtlHours: session };
}

export function normalizeSystemConfig(raw: unknown): SystemConfig {
  const body = asRecord(raw);
  return {
    dataDirectory: asString(body.dataDirectory, '—'),
    autoBackup: asString(body.autoBackup, '—'),
    version: asString(body.version, '—'),
    retention: normalizeRetention(body),
  };
}

/** /api/v1/ui/storage 返回 { items: { key: value } }，只统计键数量。 */
export function countUiStorageKeys(raw: unknown): number {
  const items = asRecord(asRecord(raw).items);
  return Object.keys(items).length;
}

async function downloadCsv(kind: ExportKind, language: Language = 'zh'): Promise<string> {
  const target = EXPORT_PATHS[kind];
  const response = await api.fetch(target.path, { headers: { Accept: 'text/csv' } });
  if (!response.ok) {
    throw new ApiError(
      dataStorageCopy(language).exportFailed(response.status),
      response.status,
      undefined,
    );
  }
  const blob = await response.blob();
  const disposition = response.headers.get('content-disposition') || '';
  const matched = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = matched?.[1] || target.fallback;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  return filename;
}

export const dataStorageApi = {
  health: () => api.request<unknown>('/api/health').then(normalizeHealth),
  databaseStatus: () =>
    api.request<unknown>('/api/v1/system/database-status').then(normalizeDatabaseStatus),
  config: () => api.request<unknown>('/api/v1/system/config').then(normalizeSystemConfig),
  uiStorageCount: () => api.request<unknown>('/api/v1/ui/storage').then(countUiStorageKeys),
  saveRetention: (patch: RetentionValues) =>
    api
      .request<unknown>('/api/v1/system/config', { method: 'PUT', json: patch })
      .then(normalizeSystemConfig),
  resetConfig: () =>
    api.request<unknown>('/api/v1/system/config/reset', { method: 'POST' }).then(normalizeSystemConfig),
  clearUiStorage: () =>
    api.request<{ ok?: boolean; count?: number }>('/api/v1/ui/storage', {
      method: 'PUT',
      json: { clearAll: true },
    }),
  exportCsv: (kind: ExportKind, language: Language = 'zh') => downloadCsv(kind, language),
};

/** 接口错误 -> 可读文案（403 单独提示权限，其余沿用服务端 message）。 */
export function describeStorageError(error: unknown, language: Language = 'zh'): string {
  const copy = dataStorageCopy(language);
  if (error instanceof ApiError) {
    if (error.status === 401) return copy.errorUnauthorized;
    if (error.status === 403) return copy.errorForbidden;
    if (error.status === 404) return copy.errorNotFound;
    return copy.errorRequestFailed(error.status, error.message);
  }
  if (error instanceof Error && error.message) return error.message;
  return copy.errorNetwork;
}

export const BACKEND_LABELS: Record<Language, Record<StorageBackend, string>> = {
  zh: {
    memory: '内存（无持久化）',
    postgresql: 'PostgreSQL',
    'postgresql-unavailable': 'PostgreSQL（不可用）',
    unknown: '未知后端',
  },
  en: {
    memory: 'In-memory (no persistence)',
    postgresql: 'PostgreSQL',
    'postgresql-unavailable': 'PostgreSQL (unavailable)',
    unknown: 'Unknown backend',
  },
};

/** 数据表名标签：语言无关的表名做键，与菜单标签（types.ts 的 MENU_LABELS）同模式的双语字典。 */
export const TABLE_LABELS: Record<string, Record<Language, string>> = {
  core_tenants: { zh: '租户', en: 'Tenants' },
  core_projects: { zh: '项目', en: 'Projects' },
  core_users: { zh: '用户', en: 'Users' },
  core_requirements: { zh: '需求', en: 'Requirements' },
  core_cases: { zh: '用例', en: 'Cases' },
  core_defects: { zh: '缺陷', en: 'Defects' },
  core_operation_logs: { zh: '操作日志', en: 'Operation logs' },
  core_notification_deliveries: { zh: '通知记录', en: 'Notification deliveries' },
  core_domain_snapshots: { zh: '领域快照', en: 'Domain snapshots' },
};

export function tableLabel(key: string, language: Language = 'zh'): string {
  return TABLE_LABELS[key]?.[language] ?? key;
}

/** 操作日志后端状态的展示文案。 */
export const OPERATION_LOG_LABELS: Record<
  Language,
  { title: string; buffered: (count: number) => string; degraded: string }
> = {
  zh: {
    title: '操作日志',
    buffered: (count) => `缓冲 ${count} 行`,
    degraded: '暂不可用，新日志先保存在内存里',
  },
  en: {
    title: 'Operation logs',
    buffered: (count) => `${count} buffered`,
    degraded: 'Unavailable; new logs are held in memory',
  },
};
