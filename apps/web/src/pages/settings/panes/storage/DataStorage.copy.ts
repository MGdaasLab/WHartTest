/**
 * 存储与数据页的双语文案（基础信息、保留策略、导出、危险操作与确认弹窗）。
 * en 与 zh 同结构，由 TypeScript 保证对称。
 */
import type { Language } from '../../../../host/ThemeProvider';

export interface DataStorageCopy {
  title: string;
  refresh: string;
  refreshing: string;
  unknownError: string;
  loadingAria: string;
  loadFailedTitle: string;
  retry: string;
  cancel: string;
  processing: string;
  operationFailed: string;
  ackLabel: string;
  tableCol: string;
  rowsCol: string;
  tagMemory: string;
  tagUnavailable: string;
  tagPersisted: string;
  tagNotPersisted: string;
  statusMemory: string;
  statusUnavailable: string;
  statusEnabled: string;
  statusDisabled: string;
  overviewTitle: string;
  backendLabel: string;
  persistenceLabel: string;
  dbPathLabel: string;
  dataDirLabel: string;
  platformVersionLabel: string;
  tableScaleTitle: string;
  tableScaleMeta: (tables: number, total: string) => string;
  noTableStatsTitle: string;
  noTableStatsMemory: string;
  noTableStatsUnavailable: string;
  noTableStatsUnknown: string;
  retentionTitle: string;
  retentionEmptyTitle: string;
  retentionEmptyDesc: string;
  retentionSaving: string;
  retentionSave: string;
  retentionFields: Record<string, { label: string; unit: string }>;
  exportTitle: string;
  exporting: string;
  export: string;
  exportLabels: Record<string, string>;
  dangerTitle: string;
  resetTitle: string;
  resetDesc: string;
  resetAction: string;
  clearUiTitle: string;
  clearUiDescPrefix: string;
  clearUiDescCount: (count: number) => string;
  clearUiDescSuffix: string;
  clearUiAction: string;
  retentionConfirmTitle: string;
  retentionConfirmDesc: string;
  retentionConfirmLabel: string;
  resetConfirmTitle: string;
  resetConfirmDesc: string;
  resetImpact1: string;
  resetImpact2: string;
  resetImpact3: string;
  resetConfirmLabel: string;
  clearUiConfirmTitle: string;
  clearUiConfirmDesc: string;
  clearUiCurrentKeys: (count: number | null) => string;
  clearUiImpact2: string;
  clearUiImpact3: string;
  clearUiConfirmLabel: string;
  fieldError: (min: number, max: number, unit: string) => string;
  retentionMismatch: (fields: string[]) => string;
  retentionSaved: string;
  retentionIncomplete: string;
  configReset: string;
  uiCleared: (count: number) => string;
  exported: (filename: string) => string;
  exportFailed: (status: number) => string;
  errorUnauthorized: string;
  errorForbidden: string;
  errorNotFound: string;
  errorRequestFailed: (status: number, message: string) => string;
  errorNetwork: string;
}

const zh: DataStorageCopy = {
  title: '存储与数据',
  refresh: '刷新',
  refreshing: '刷新中…',
  unknownError: '未知错误',
  loadingAria: '正在加载存储信息',
  loadFailedTitle: '存储信息加载失败',
  retry: '重试',
  cancel: '取消',
  processing: '处理中…',
  operationFailed: '操作失败，请稍后重试。',
  ackLabel: '我已了解上述影响，确认继续',
  tableCol: '数据表',
  rowsCol: '记录数',
  tagMemory: '内存模式',
  tagUnavailable: '数据库不可用',
  tagPersisted: '持久化',
  tagNotPersisted: '未持久化',
  statusMemory: '未启用（内存模式）',
  statusUnavailable: '数据库不可用（数据不会落盘，重启后丢失；请检查 PostgreSQL 连接）',
  statusEnabled: '已启用',
  statusDisabled: '未启用',
  overviewTitle: '存储概况',
  backendLabel: '存储后端',
  persistenceLabel: '持久化状态',
  dbPathLabel: '数据库路径 / DSN',
  dataDirLabel: '数据目录',
  platformVersionLabel: '平台版本',
  tableScaleTitle: '表 / 记录规模',
  tableScaleMeta: (tables, total) => `${tables} 张表 · 共 ${total} 行`,
  noTableStatsTitle: '没有可用的表级统计',
  noTableStatsMemory:
    '当前为显式内存模式，不落盘也不提供表统计；设置 DATABASE_URL 指向 PostgreSQL 16 并重启后这里会显示各表记录数。',
  noTableStatsUnavailable: 'PostgreSQL 不可用，无法读取表统计；请检查数据库连接后重启服务。',
  noTableStatsUnknown: '后端未返回 tableCounts，可能是数据库尚未初始化。',
  retentionTitle: '数据保留策略',
  retentionEmptyTitle: '后端未返回保留策略字段',
  retentionEmptyDesc: '/api/v1/system/config 缺少 artifactRetentionDays 等字段，暂不能编辑。',
  retentionSaving: '保存中…',
  retentionSave: '保存策略',
  retentionFields: {
    artifactRetentionDays: { label: '产物保留', unit: '天' },
    auditRetentionDays: { label: '审计日志保留', unit: '天' },
    sessionTtlHours: { label: '会话有效期', unit: '小时' },
  },
  exportTitle: '数据导出',
  exporting: '导出中…',
  export: '导出',
  exportLabels: {
    users: '用户管理 CSV',
    organizations: '组织架构 CSV',
    audit: '审计日志 CSV',
  },
  dangerTitle: '危险操作',
  resetTitle: '重置系统配置',
  resetDesc: '把语言、保留策略等系统配置恢复为默认值；本页保留天数会回到 30 天 / 180 天 / 24 小时。',
  resetAction: '重置配置',
  clearUiTitle: '清空界面偏好存储',
  clearUiDescPrefix: '删除后端记录的界面偏好键（wharttest.* / whart-*）',
  clearUiDescCount: (count) => `，当前 ${count} 个`,
  clearUiDescSuffix: '；列宽、折叠状态等会回到默认。',
  clearUiAction: '清空存储',
  retentionConfirmTitle: '保存保留策略',
  retentionConfirmDesc: '确认更新以下数据保留策略：',
  retentionConfirmLabel: '保存并校验',
  resetConfirmTitle: '重置系统配置',
  resetConfirmDesc: '将全部系统配置恢复为默认值：',
  resetImpact1: '系统配置里的主题 / 密度 / 日期格式字段复位为默认值（界面外观按账号设置走，不受影响）',
  resetImpact2: '保留策略恢复为 30 天 / 180 天 / 24 小时',
  resetImpact3: '其他系统配置项一并复位，需重新调整',
  resetConfirmLabel: '重置配置',
  clearUiConfirmTitle: '清空界面偏好存储',
  clearUiConfirmDesc: '将清空已保存的界面偏好设置：',
  clearUiCurrentKeys: (count) =>
    `当前界面偏好键：${count === null ? '未知' : `${count} 个`}`,
  clearUiImpact2: '列宽、折叠状态、上次选择等会回到默认值',
  clearUiImpact3: '该操作不可撤销',
  clearUiConfirmLabel: '清空存储',
  fieldError: (min, max, unit) => `请输入 ${min}–${max} 之间的整数${unit}`,
  retentionMismatch: (fields) => `已提交，但后端回读不一致：${fields.join('、')}`,
  retentionSaved: '保留策略已保存并回读校验通过。',
  retentionIncomplete: '保留策略存在未修正的输入，请先检查。',
  configReset: '系统配置已恢复默认值。',
  uiCleared: (count) => `界面偏好存储已清空（剩余 ${count} 个键）。`,
  exported: (filename) => `已导出 ${filename}。`,
  exportFailed: (status) => `导出失败（HTTP ${status}）`,
  errorUnauthorized: '登录状态已失效，请重新登录。',
  errorForbidden: '当前账号没有此项操作权限，请联系平台管理员。',
  errorNotFound: '后端未提供该接口（HTTP 404），请确认服务版本。',
  errorRequestFailed: (status, message) => `请求失败（HTTP ${status}）：${message}`,
  errorNetwork: '网络异常，请稍后重试。',
};

const en: DataStorageCopy = {
  title: 'Storage',
  refresh: 'Refresh',
  refreshing: 'Refreshing…',
  unknownError: 'Unknown error',
  loadingAria: 'Loading storage information',
  loadFailedTitle: 'Failed to load storage information',
  retry: 'Retry',
  cancel: 'Cancel',
  processing: 'Processing…',
  operationFailed: 'Operation failed. Please try again later.',
  ackLabel: 'I understand the impact and want to continue',
  tableCol: 'Table',
  rowsCol: 'Rows',
  tagMemory: 'In-memory',
  tagUnavailable: 'Database unavailable',
  tagPersisted: 'Persisted',
  tagNotPersisted: 'Not persisted',
  statusMemory: 'Disabled (in-memory mode)',
  statusUnavailable: 'Database unavailable (data is not persisted and is lost on restart; check the PostgreSQL connection)',
  statusEnabled: 'Enabled',
  statusDisabled: 'Disabled',
  overviewTitle: 'Storage overview',
  backendLabel: 'Storage backend',
  persistenceLabel: 'Persistence',
  dbPathLabel: 'Database path / DSN',
  dataDirLabel: 'Data directory',
  platformVersionLabel: 'Platform version',
  tableScaleTitle: 'Tables / row counts',
  tableScaleMeta: (tables, total) => `${tables} tables · ${total} rows`,
  noTableStatsTitle: 'No table statistics available',
  noTableStatsMemory:
    'Running in explicit in-memory mode: data is not persisted and no table statistics are available. Set DATABASE_URL to PostgreSQL 16 and restart to see per-table row counts.',
  noTableStatsUnavailable: 'PostgreSQL is unavailable, so table statistics cannot be read. Check the database connection and restart.',
  noTableStatsUnknown: 'The backend did not return tableCounts; the database may not be initialized yet.',
  retentionTitle: 'Data retention policy',
  retentionEmptyTitle: 'Backend did not return retention fields',
  retentionEmptyDesc: '/api/v1/system/config is missing artifactRetentionDays and related fields; editing is unavailable.',
  retentionSaving: 'Saving…',
  retentionSave: 'Save policy',
  retentionFields: {
    artifactRetentionDays: { label: 'Artifact retention', unit: 'days' },
    auditRetentionDays: { label: 'Audit log retention', unit: 'days' },
    sessionTtlHours: { label: 'Session lifetime', unit: 'hours' },
  },
  exportTitle: 'Data export',
  exporting: 'Exporting…',
  export: 'Export',
  exportLabels: {
    users: 'Users CSV',
    organizations: 'Organizations CSV',
    audit: 'Audit logs CSV',
  },
  dangerTitle: 'Danger zone',
  resetTitle: 'Reset system configuration',
  resetDesc:
    'Restore language, retention policy, and other system configuration to defaults; retention on this page returns to 30 days / 180 days / 24 hours.',
  resetAction: 'Reset configuration',
  clearUiTitle: 'Clear UI preference storage',
  clearUiDescPrefix: 'Delete backend-stored UI preference keys (wharttest.* / whart-*)',
  clearUiDescCount: (count) => `; ${count} currently`,
  clearUiDescSuffix: '; column widths, collapsed state, and similar preferences return to defaults.',
  clearUiAction: 'Clear storage',
  retentionConfirmTitle: 'Save retention policy',
  retentionConfirmDesc: 'Update the following data retention policy:',
  retentionConfirmLabel: 'Save & verify',
  resetConfirmTitle: 'Reset system configuration',
  resetConfirmDesc: 'Restore all system configuration to defaults:',
  resetImpact1:
    'Theme / density / date format fields in system configuration return to defaults (interface appearance follows personal preferences and is not affected)',
  resetImpact2: 'Retention returns to 30 days / 180 days / 24 hours',
  resetImpact3: 'Other system settings also reset and must be reconfigured',
  resetConfirmLabel: 'Reset configuration',
  clearUiConfirmTitle: 'Clear UI preference storage',
  clearUiConfirmDesc: 'This clears saved UI preference settings:',
  clearUiCurrentKeys: (count) =>
    `Current UI preference keys: ${count === null ? 'unknown' : count}`,
  clearUiImpact2: 'Column widths, collapsed state, and last selections return to defaults',
  clearUiImpact3: 'This action cannot be undone',
  clearUiConfirmLabel: 'Clear storage',
  fieldError: (min, max, unit) => `Enter an integer between ${min} and ${max} ${unit}`,
  retentionMismatch: (fields) => `Submitted, but backend read-back mismatch: ${fields.join(', ')}`,
  retentionSaved: 'Retention policy saved and verified by read-back.',
  retentionIncomplete: 'The retention policy has invalid input. Please fix it first.',
  configReset: 'System configuration has been reset to defaults.',
  uiCleared: (count) => `UI preference storage cleared (${count} keys remaining).`,
  exported: (filename) => `Exported ${filename}.`,
  exportFailed: (status) => `Export failed (HTTP ${status})`,
  errorUnauthorized: 'Session expired. Please sign in again.',
  errorForbidden: 'You do not have permission for this operation. Contact the platform administrator.',
  errorNotFound: 'Backend does not provide this endpoint (HTTP 404); check the server version.',
  errorRequestFailed: (status, message) => `Request failed (HTTP ${status}): ${message}`,
  errorNetwork: 'Network error. Please try again later.',
};

export const DATA_STORAGE_COPY: Record<Language, DataStorageCopy> = { zh, en };

export function dataStorageCopy(language: Language): DataStorageCopy {
  return DATA_STORAGE_COPY[language] ?? zh;
}
