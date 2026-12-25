/**
 * 插件市场页的类型、枚举与展示辅助。
 * 字段与后端 Control Plane API 的真实响应一一对应（camelCase，2026-11-20 curl 实测），
 * 不做字段臆造；展示辅助只做文案/格式化映射。
 */

import type { Language } from '../../host/i18n';

export type MarketView = 'market' | 'installed' | 'updates';
export type PluginKind = 'functional' | 'integration';
export type KindFilter = 'all' | PluginKind;
export type SortBy = 'recommend' | 'installs' | 'rating';
export type BatchAction = 'enable' | 'disable' | 'uninstall';
/** 单张卡片当前启停请求的方向；启停都可并行，按 pluginId 分别记录。 */
export type PluginToggleDirection = 'enable' | 'disable';
export type Retention = 'keep' | 'export' | 'purge';
export type DetailTab = 'overview' | 'versions' | 'permissions' | 'apis' | 'deps';
export type PluginNavScope = 'platform' | 'project';
export type PluginNavMode = 'standalone' | 'group';

export type PluginInteropConsumeStatus =
  | 'available'
  | 'not_installed'
  | 'disabled'
  | 'export_missing'
  | 'mode_mismatch';

export interface PluginInteropExport {
  name: string;
  kind: 'data' | 'action';
  mode: 'read' | 'write';
  title: string;
  titleEn?: string | null;
  description: string;
  descriptionEn?: string | null;
  permission: string;
  scope: 'project' | 'platform';
  deprecated?: boolean;
  deprecatedReason?: string | null;
  deprecatedReasonEn?: string | null;
  inputSchema?: Record<string, unknown>;
  outputSchema?: Record<string, unknown>;
}

export interface PluginInteropConsume {
  pluginId: string;
  pluginName: string;
  export: string;
  mode: 'read' | 'write';
  optional: boolean;
  reason?: string;
  reasonEn?: string | null;
  targetKind?: 'data' | 'action' | null;
  targetMode?: 'read' | 'write' | null;
  status: PluginInteropConsumeStatus;
}

export interface PluginInteropConsumer {
  pluginId: string;
  name: string;
  pluginName?: string;
  enabled: boolean;
  optional: boolean;
  exports: string[];
}

export interface PluginInteropSummary {
  exports: PluginInteropExport[];
  consumes: PluginInteropConsume[];
  consumers: PluginInteropConsumer[];
}

export interface PluginNavPlacementConfig {
  scope: PluginNavScope;
  mode: PluginNavMode;
  groupKey: string;
  label?: string;
  icon?: string;
  order?: number | null;
}

export interface PluginNavGroupOption {
  key: string;
  labelZh: string;
  labelEn: string;
}

export interface PluginPlacementBundle {
  pluginId: string;
  isCore?: boolean;
  defaultPlacement: PluginNavPlacementConfig;
  override: (PluginNavPlacementConfig & { updatedBy?: string; updatedAt?: string }) | null;
  effective: PluginNavPlacementConfig;
  availableGroups: {
    platform: PluginNavGroupOption[];
    project: PluginNavGroupOption[];
  };
}
export type PluginStatusCode =
  | 'installed'
  | 'disabled'
  | 'updatable'
  | 'not_installed'
  | 'pending'
  | 'load_failed'
  | 'verify_failed'
  | 'verify_error'
  | 'not_loaded';

/** GET /api/v1/market/plugins 的条目（目录为空时返回 []；安装过的插件会并入目录）。 */
export interface MarketPlugin {
  marketId: string;
  pluginId: string;
  name: string;
  nameEn?: string | null;
  scope: string;
  kind: PluginKind;
  official: boolean;
  trust: string;
  rating: number;
  installs: number;
  version: string;
  latest: string;
  defaultInstalled: boolean;
  defaultEnabledInBase: boolean;
  entry: string | null;
  entryLabel: string | null;
  desc: string;
  descEn?: string | null;
  notes: string[];
  tags: string[];
  dependents: Array<{ name: string; meta: string }>;
  installed: boolean;
  enabled: boolean;
  pending: boolean;
  unsigned: boolean;
  hasUpdate: boolean;
  status?: PluginStatusCode;
  statusLabel: string;
  compatible: boolean;
  snapshots: string[];
  localPackage?: boolean;
  bundled?: boolean;
  canUninstall?: boolean;
  pluginScope?: PluginNavScope;
  navPlacement?: PluginNavPlacementConfig;
  exportsCount?: number;
  interopConsumers?: PluginInteropConsumer[];
}

export interface MarketCounts {
  market: number;
  installed: number;
  updatable: number;
  pending: number;
}

export interface MarketPayload {
  items: MarketPlugin[];
  total: number;
  counts: MarketCounts;
  lastSync: string;
}

export interface MarketQuery {
  view: MarketView;
  kind: KindFilter;
  keyword: string;
  sortBy: SortBy;
}

/** GET /api/v1/plugins/{id}/detail */
export interface PluginDetail {
  pluginId: string;
  marketId: string;
  name: string;
  nameEn?: string | null;
  descriptionEn?: string | null;
  version: string;
  latest: string;
  tier: string;
  kind: string;
  distribution: string;
  installed: boolean;
  enabled: boolean;
  bundled?: boolean;
  canUninstall?: boolean;
  pluginScope?: PluginNavScope;
  navPlacement?: PluginNavPlacementConfig;
  overview: {
    contributions: string[];
    entry: string | null;
    dataClass: string;
    retention: string;
    notes: string[];
  };
  versions: {
    current: string;
    snapshots: string[];
    compatibilityMatrix: { kernel: string; protocol: string; python: string };
  };
  permissions: {
    capabilities: string[];
    rbacPermissions: string[];
    networkPolicy: string;
    quotas: Record<string, string>;
  };
  dependencies: {
    inject: string[];
    provides: string[];
    referencedObjects: Array<{ name: string; meta: string }>;
    auditEvents: Array<Record<string, unknown>>;
  };
  interop?: PluginInteropSummary;
}

/** GET /api/v1/plugins/{id}/diagnostics */
export interface PluginDiagnostics {
  pluginId: string;
  state: string;
  tier: string;
  distribution: string;
  compatible: boolean;
  missingServices: string[];
  missingExports?: PluginInteropConsume[];
  serviceProviders: Record<string, string>;
  reason: string;
  logs: string[];
}

/** GET /api/v1/plugins/{id}/entitlement（免费插件只返回 pluginId / free / state）。 */
export interface PluginEntitlement {
  pluginId: string;
  state: string;
  free?: boolean;
  sku?: string;
  readOnly?: boolean;
  upgradeAllowed?: boolean;
  seatsTotal?: number;
  seatsUsed?: number;
  seatMode?: string;
  features?: string[];
  graceRemainingDays?: number;
  reason?: string;
}

export interface PluginSeat {
  tenantId: string;
  pluginId: string;
  userId: string;
  assignedAt: number;
  lastActiveAt: number;
  status: string;
}

/** GET /api/v1/plugins/{id}/seats */
export interface PluginSeats {
  pluginId: string;
  seatMode?: string;
  used: number;
  total: number;
  seats: PluginSeat[];
}

export interface PluginUsageEvent {
  tenantId: string;
  pluginId: string;
  userId: string;
  event: string;
  at: number;
}

/** GET /api/v1/plugins/{id}/usage */
export interface PluginUsage {
  pluginId: string;
  events: PluginUsageEvent[];
}

export interface BatchResult {
  ok: boolean;
  action: string;
  processed: string[];
  count: number;
  failed?: Array<{ pluginId: string; code: string; reason: string }>;
}

export interface UninstallResult {
  uninstalled: boolean;
  pluginId: string;
  dataDisposition: { pluginId: string; dataClass: string; action: string };
}

export interface RollbackResult {
  ok: boolean;
  pluginId: string;
  rolledBackTo: string;
  migrationNote: string;
}

export interface DetailBundle {
  detail: PluginDetail;
  diagnostics: PluginDiagnostics | null;
  entitlement: PluginEntitlement | null;
  seats: PluginSeats | null;
  usage: PluginUsage | null;
  placement: PluginPlacementBundle | null;
}

/** 单次写操作后的目录补丁（后端部分写接口不回写市场目录，见页面说明）。 */
export interface MarketPatch {
  /** 操作前的版本；服务端版本变化后补丁自动失效。 */
  fromVersion: string;
  version?: string;
  latest?: string;
  status?: PluginStatusCode;
  statusLabel?: string;
  installed?: boolean;
  enabled?: boolean;
}

export const VIEW_PARAM: Record<MarketView, string> = {
  market: 'market',
  installed: 'installed',
  updates: 'updatable',
};

export function kindLabel(kind: string, language: Language = 'zh'): string {
  const isEn = language === 'en';
  if (kind === 'functional' || kind === 'module') return isEn ? 'Module' : '功能模块';
  if (kind === 'integration') return isEn ? 'Integration' : '集成连接器';
  if (kind === 'ui') return isEn ? 'UI Plugin' : 'UI 插件';
  return kind;
}

export function trustLabel(trust: string, language: Language = 'zh'): string {
  const isEn = language === 'en';
  if (trust === 'T0') return isEn ? 'T0 Trusted' : 'T0 内置';
  if (trust === 'T1') return isEn ? 'T1 Managed' : 'T1 受管';
  if (trust === 'T2') return isEn ? 'T2 Sandboxed' : 'T2 隔离';
  return trust;
}

const KNOWN_STATUS_CODES: ReadonlySet<string> = new Set([
  'installed',
  'disabled',
  'updatable',
  'not_installed',
  'pending',
  'load_failed',
  'verify_failed',
  'verify_error',
  'not_loaded',
]);

export function resolvePluginStatus(
  item: Pick<MarketPlugin, 'status' | 'pending' | 'hasUpdate' | 'installed' | 'enabled'>,
): PluginStatusCode {
  if (item.status && KNOWN_STATUS_CODES.has(item.status)) {
    return item.status as PluginStatusCode;
  }
  if (item.pending) return 'pending';
  if (item.hasUpdate) return 'updatable';
  if (item.installed && item.enabled) return 'installed';
  if (item.installed) return 'disabled';
  return 'not_installed';
}

export function statusTone(status: PluginStatusCode): 'success' | 'warning' | 'idle' | 'outline' | 'accent' {
  if (status === 'installed') return 'success';
  if (
    status === 'updatable' ||
    status === 'load_failed' ||
    status === 'verify_failed' ||
    status === 'verify_error'
  ) {
    return 'warning';
  }
  if (status === 'disabled' || status === 'not_loaded') return 'idle';
  if (status === 'pending') return 'accent';
  return 'outline';
}

/** 状态 → AntD Tag 的语义色：主题 Token 负责实际颜色，CSS 类继续负责项目视觉。 */
export function statusColor(status: PluginStatusCode): 'success' | 'warning' | 'processing' | 'default' {
  const tone = statusTone(status);
  if (tone === 'success') return 'success';
  if (tone === 'warning') return 'warning';
  if (tone === 'accent') return 'processing';
  return 'default';
}

const TINTS = ['tint-blue', 'tint-indigo', 'tint-teal', 'tint-purple', 'tint-orange', 'tint-green'];

/** 按 id 稳定分配主题 tint（用首字字母块做视觉锚点，不引入图标依赖）。 */
export function tintOf(id: string): string {
  let hash = 0;
  for (let i = 0; i < id.length; i += 1) hash = (hash * 31 + id.charCodeAt(i)) >>> 0;
  return TINTS[hash % TINTS.length];
}

export function monogram(name: string): string {
  const trimmed = name.trim();
  return trimmed ? Array.from(trimmed)[0].toUpperCase() : '?';
}

export function formatInstalls(value: number): string {
  if (!Number.isFinite(value)) return '—';
  if (value >= 1000) {
    const k = Math.round(value / 100) / 10;
    return `${k % 1 === 0 ? k.toFixed(0) : k.toFixed(1)}k`;
  }
  return String(value);
}

/** 席位/用量接口的时间戳是秒级 epoch。 */
export function formatEpoch(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds <= 0) return '—';
  const date = new Date(seconds * 1000);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/** 旧清单未声明英文名时的展示兜底；后端 nameEn/descEn 优先。 */
const MARKET_PLUGIN_FALLBACK_EN: Record<string, { name: string; desc?: string }> = {
  'com.wharttest.api-testing': {
    name: 'API Testing',
    desc: 'API definitions and API case tree (multi-level folders, cascade delete), OpenAPI/Swagger import for APIs and data models, scenario orchestration with CSV data-driven runs, online debugging (including multipart/form-data), batch execution and run reports. AI can generate API and scenario cases from test cases and imported APIs after inspecting existing cases and environment config; saves run real self-tests against the project environment, preserve manual adjustments on updates, and report unverified environments honestly.',
  },
  'com.wharttest.requirements': {
    name: 'Requirements',
    desc: 'Project-level requirement documents and requirement items: parses .docx/.pdf/.md/.txt files, keeps version history and diffs, binds project versions, and supports AI module splitting and document review.',
  },
  'com.wharttest.test-cases': {
    name: 'Test Cases',
    desc: 'Write and review functional test cases; link requirements, generate cases from requirements with AI, optimize individual cases, import/export Excel, and bind data to project versions.',
  },
  'com.wharttest.ui-automation': {
    name: 'UI Automation',
    desc: 'Project-level Web UI automation: page element library (POM multi-locators and one-click URL capture), visual step case and suite orchestration, real Playwright execution with screenshot reports, AI step generation / smart locators / failure diagnosis, and executable pytest script export.',
  },
  'com.wharttest.voice-input': {
    name: 'Voice Input',
    desc: 'Transcribe recordings locally with SenseVoice; dependencies must be installed on first use.',
  },
  'custom.test-plan': {
    name: 'Test Plan Management',
    desc: 'Create and manage test plans and their execution scope.',
  },
  'custom.defect-manager': {
    name: 'Defect Management',
    desc: 'Record, track, and manage defects across their lifecycle.',
  },
};

const MARKET_PLUGIN_NAME_FALLBACK_EN: Record<string, string> = {
  接口测试: 'API Testing',
  需求管理: 'Requirements',
  测试用例: 'Test Cases',
  'UI 自动化': 'UI Automation',
  语音输入: 'Voice Input',
  测试计划管理: 'Test Plan Management',
  缺陷管理: 'Defect Management',
};

export function localizeMarketPlugin(item: MarketPlugin, language: Language): MarketPlugin {
  if (language !== 'en') return item;
  const fallback =
    MARKET_PLUGIN_FALLBACK_EN[item.pluginId] ??
    (MARKET_PLUGIN_NAME_FALLBACK_EN[item.name]
      ? { name: MARKET_PLUGIN_NAME_FALLBACK_EN[item.name] }
      : undefined);
  const name = (item.nameEn || '').trim() || fallback?.name || item.name;
  const desc = (item.descEn || '').trim() || fallback?.desc || item.desc;
  return { ...item, name, desc };
}
