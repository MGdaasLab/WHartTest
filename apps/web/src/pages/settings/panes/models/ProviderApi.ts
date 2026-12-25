import { api, ApiError } from '../../../../lib/api';
import type { Language } from '../../../../host';
import {
  DEFAULT_ADVANCED_VALUES,
  MAX_MODEL_CONCURRENCY,
  MAX_MODEL_SYSTEM_PROMPT_CHARS,
  MAX_MODEL_TIMEOUT_SECONDS,
  MIN_MODEL_CONCURRENCY,
  MIN_MODEL_TIMEOUT_SECONDS,
  createHeaderEntry,
  draftFromModel,
  formatMaxOutputTokens,
  lookupModelCatalog,
  notifyAiModelsChanged,
  parseContextWindowTokens,
  parseMaxOutputTokens,
  parseModelMaxIters,
  type AiModelDraft,
  type AiModelRecord,
  type CustomHeaderEntry,
  type DeleteModelResult,
  type ModelTestResult,
} from './ModelConfigApi';
import { providerErrorText, type ProviderProtocol } from './ProviderCopy';

import { providerHeaderRows, providerPayload, setModelDefaultPayload } from './ProviderPool';
import { catalogBatchDefaults, groupByDefaults, type BatchGroup } from './ProviderCatalogDefaults';
import { buildCatalogPatch } from './ModelConfigLimits';

export {
  groupModelsByProvider,
  probeState,
  providerPayload,
  routeModelGroups,
  validateProviderDraft,
  type ModelGroup,
  type ProviderFieldFailure,
} from './ProviderPool';

/**
 * 模型池（服务商 → 模型）接口适配层：字段与 /api/v1/ai/providers* 的真实响应一一对应。
 * 服务商持有协议 / Base URL / 密钥 / 自定义请求头；模型只保留自己的参数。
 * 模型写操作仍走 /api/v1/ai/models/{id}，但带上 providerId，因此不再提交 baseUrl / apiKey / vendor（契约 §4.3）。
 */

export const PROVIDER_PROBE_STATUSES = ['ok', 'error', 'never'] as const;
export type ProviderProbeStatus = (typeof PROVIDER_PROBE_STATUSES)[number];

export interface AiProviderRecord {
  id: string;
  name: string;
  /** 预设键（DeepSeek / OpenAI / … / custom），即扁平模型记录上的 provider。 */
  providerKey: string;
  protocol: ProviderProtocol;
  baseUrl: string;
  hasApiKey: boolean;
  apiKeyMasked: string;
  customHeaderNames: string[];
  /** 与模型记录一致：{headerName: 掩码值}（服务端 provider_view 的原样形状）。 */
  customHeadersMasked: Record<string, string>;
  enabled: boolean;
  probeStatus: ProviderProbeStatus | string;
  probeAt: string | null;
  probeLatencyMs: number | null;
  probeMessage: string | null;
  modelCount: number;
  sortOrder: number;
  rev: number;
}

/** 迁移告警条目：服务端只记模型 id 与静态原因码，文案在前端本地化。 */
export interface PoolMigrationWarning {
  modelId?: string;
  reason?: string;
}

/** 迁移告警（启动期迁移带告警时服务端在列表响应里给出，页面顶部一条可关闭提示）。 */
export interface PoolMigrationNotice {
  providers: number;
  models: number;
  warnings?: PoolMigrationWarning[];
}

export interface AiProviderList {
  items: AiProviderRecord[];
  total: number;
  /** 启动期迁移带告警时服务端随列表一起下发（页面顶部一条可关闭提示）。 */
  migration?: PoolMigrationNotice;
}

export interface ProviderDraft {
  id: string | null;
  name: string;
  providerKey: string;
  protocol: ProviderProtocol;
  baseUrl: string;
  /** 只写不读：留空表示沿用服务端已存密钥。 */
  apiKey: string;
  clearApiKey: boolean;
  customHeaders: CustomHeaderEntry[];
  enabled: boolean;
}

export interface ProviderProbeResult {
  ok: boolean;
  latencyMs: number;
  message?: string;
}

export interface ProviderRemoteModel {
  modelId: string;
  name?: string;
}

export interface ProviderRemoteModels {
  items: ProviderRemoteModel[];
  source?: string;
}

export interface ProviderBatchDefaults {
  /** 目录识别出的向量模型按向量建（与「新建模型」表单的自动填充同一规则）；缺省 chat。 */
  modelType?: 'chat' | 'embedding';
  contextWindow?: string;
  maxOutput?: number;
  reasoningLevels?: string[];
  defaultReasoningLevel?: string;
  supportsVision?: boolean;
  supportsTools?: boolean;
}

export interface ProviderBatchResult {
  created: AiModelRecord[];
  skipped: { modelId: string; reason: string }[];
}

export interface DeleteProviderResult {
  deleted: string;
  name?: string;
  modelsRemoved?: number;
}

/** 服务商下的模型行草稿：在平台模型草稿之上补「档位映射」。 */
export interface ProviderModelDraft extends AiModelDraft {
  levelMapping: Record<string, string>;
}

export function emptyProviderDraft(protocol: ProviderProtocol = 'openai-completions'): ProviderDraft {
  return {
    id: null,
    name: '',
    providerKey: 'custom',
    protocol,
    baseUrl: '',
    apiKey: '',
    clearApiKey: false,
    customHeaders: [],
    enabled: true,
  };
}

export function providerDraftFromRecord(record: AiProviderRecord): ProviderDraft {
  // 读对象与模型记录同一形状：customHeadersMasked = {headerName: 掩码}（规则在 ProviderPool）。
  const headers = providerHeaderRows(record).map((row) =>
    createHeaderEntry(row.key, '', row.maskedValue),
  );
  return {
    id: record.id,
    name: record.name,
    providerKey: record.providerKey,
    protocol: record.protocol,
    baseUrl: record.baseUrl,
    apiKey: '',
    clearApiKey: false,
    customHeaders: headers,
    enabled: record.enabled,
  };
}

/** 模型行草稿：来自平台扁平记录（协议与密钥已上收到服务商，这里不再携带）。 */
export function modelRowDraft(record: AiModelRecord): ProviderModelDraft {
  return {
    ...draftFromModel(record),
    levelMapping: normalizeLevelMapping(record.levelMapping),
  };
}

export function emptyModelRowDraft(contextWindow = '128K'): ProviderModelDraft {
  return {
    id: null,
    protocol: 'openai-completions',
    provider: '',
    name: '',
    modelId: '',
    baseUrl: '',
    apiKey: '',
    contextWindow,
    modelType: 'chat',
    enabled: true,
    isDefault: false,
    reasoningLevels: ['off', 'low', 'medium', 'high'],
    defaultReasoningLevel: 'medium',
    temperature: String(DEFAULT_ADVANCED_VALUES.temperature),
    topP: String(DEFAULT_ADVANCED_VALUES.topP),
    maxOutput: formatMaxOutputTokens(DEFAULT_ADVANCED_VALUES.maxOutput),
    maxIters: '',
    timeout: String(DEFAULT_ADVANCED_VALUES.timeout),
    concurrency: String(DEFAULT_ADVANCED_VALUES.concurrency),
    stream: DEFAULT_ADVANCED_VALUES.stream,
    fallbackEnabled: false,
    fallbackModel: '',
    systemPrompt: '',
    supportsVision: false,
    supportsTools: true,
    customHeaders: [],
    levelMapping: {},
  };
}

function normalizeLevelMapping(raw: Record<string, string> | null | undefined): Record<string, string> {
  const out: Record<string, string> = {};
  if (!raw) return out;
  Object.entries(raw).forEach(([level, value]) => {
    if (typeof value === 'string' && value.trim()) out[level] = value.trim();
  });
  return out;
}

/** 模型写请求体：带上 providerId，且不含 baseUrl / apiKey / vendor / customHeaders（契约 §4.3）。 */
export function providerModelPayload(providerId: string, draft: ProviderModelDraft): Record<string, unknown> {
  const isEmbedding = draft.modelType === 'embedding';
  const mapping = normalizeLevelMapping(draft.levelMapping);
  return {
    providerId,
    name: draft.name.trim(),
    modelId: draft.modelId.trim(),
    modelType: draft.modelType,
    contextWindow: draft.contextWindow.trim() || '128K',
    enabled: draft.enabled,
    isDefault: draft.isDefault,
    reasoningLevels: isEmbedding ? [] : draft.reasoningLevels,
    defaultReasoningLevel: isEmbedding ? null : draft.defaultReasoningLevel,
    levelMapping: isEmbedding || Object.keys(mapping).length === 0 ? null : mapping,
    temperature: draft.temperature.trim() === '' ? DEFAULT_ADVANCED_VALUES.temperature : Number(draft.temperature),
    topP: draft.topP.trim() === '' ? DEFAULT_ADVANCED_VALUES.topP : Number(draft.topP),
    maxOutput: parseMaxOutputTokens(draft.maxOutput) ?? DEFAULT_ADVANCED_VALUES.maxOutput,
    maxIters: isEmbedding ? null : parseModelMaxIters(draft.maxIters).value,
    timeout: draft.timeout.trim() === '' ? DEFAULT_ADVANCED_VALUES.timeout : Number.parseInt(draft.timeout, 10),
    concurrency:
      draft.concurrency.trim() === '' ? DEFAULT_ADVANCED_VALUES.concurrency : Number.parseInt(draft.concurrency, 10),
    stream: isEmbedding ? false : draft.stream,
    fallbackEnabled: draft.fallbackEnabled,
    fallbackModel: draft.fallbackEnabled && draft.fallbackModel.trim() ? draft.fallbackModel.trim() : null,
    systemPrompt: isEmbedding ? '' : draft.systemPrompt,
    supportsVision: isEmbedding ? false : draft.supportsVision,
    supportsTools: isEmbedding ? false : draft.supportsTools,
  };
}

export interface ModelFieldFailure {
  message: string;
  /** 行内字段键（不含行前缀），用于聚焦与 aria-invalid。 */
  fieldId: string;
  inAdvanced?: boolean;
}

/**
 * 模型行保存前校验（对应后端 invalid_model_param）。
 * 与服务商解耦后这里不再校验 Base URL——协议与地址来自服务商行。
 */
export function validateModelRow(
  draft: ProviderModelDraft,
  copy: {
    errName: string;
    errModelId: string;
    errReasoningLevels: string;
    errTemperature: string;
    errTopP: string;
    errMaxOutput: string;
    errMaxOutputExceedsContext: (ctx: string) => string;
    errMaxIters: string;
    errTimeout: string;
    errConcurrency: string;
    errFallbackModel: string;
    errSystemPromptLength: string;
  },
): ModelFieldFailure | null {
  if (!draft.name.trim()) return { message: copy.errName, fieldId: 'name' };
  if (!draft.modelId.trim()) return { message: copy.errModelId, fieldId: 'model-id' };
  if (draft.modelType === 'chat' && !draft.reasoningLevels.length) {
    return { message: copy.errReasoningLevels, fieldId: 'levels' };
  }
  if (draft.modelType === 'chat') {
    const temp = Number(draft.temperature.trim() || DEFAULT_ADVANCED_VALUES.temperature);
    if (!Number.isFinite(temp) || temp < 0 || temp > 2) {
      return { message: copy.errTemperature, fieldId: 'temperature', inAdvanced: true };
    }
    const topP = Number(draft.topP.trim() || DEFAULT_ADVANCED_VALUES.topP);
    if (!Number.isFinite(topP) || topP <= 0 || topP > 1) {
      return { message: copy.errTopP, fieldId: 'top-p', inAdvanced: true };
    }
    const maxOut = parseMaxOutputTokens(draft.maxOutput);
    if (maxOut === null) {
      return { message: copy.errMaxOutput, fieldId: 'max-output', inAdvanced: true };
    }
    const ctxTokens = parseContextWindowTokens(draft.contextWindow);
    if (ctxTokens !== null && maxOut > ctxTokens) {
      return {
        message: copy.errMaxOutputExceedsContext(draft.contextWindow.trim() || formatMaxOutputTokens(ctxTokens)),
        fieldId: 'max-output',
        inAdvanced: true,
      };
    }
    if (!parseModelMaxIters(draft.maxIters).valid) {
      return { message: copy.errMaxIters, fieldId: 'max-iters', inAdvanced: true };
    }
    if (draft.systemPrompt.length > MAX_MODEL_SYSTEM_PROMPT_CHARS) {
      return { message: copy.errSystemPromptLength, fieldId: 'system-prompt', inAdvanced: true };
    }
  }
  const timeoutRaw = draft.timeout.trim() || String(DEFAULT_ADVANCED_VALUES.timeout);
  const timeout = Number(timeoutRaw);
  if (!Number.isInteger(timeout) || timeout < MIN_MODEL_TIMEOUT_SECONDS || timeout > MAX_MODEL_TIMEOUT_SECONDS) {
    return { message: copy.errTimeout, fieldId: 'timeout', inAdvanced: true };
  }
  const concRaw = draft.concurrency.trim() || String(DEFAULT_ADVANCED_VALUES.concurrency);
  const conc = Number(concRaw);
  if (!Number.isInteger(conc) || conc < MIN_MODEL_CONCURRENCY || conc > MAX_MODEL_CONCURRENCY) {
    return { message: copy.errConcurrency, fieldId: 'concurrency', inAdvanced: true };
  }
  if (draft.fallbackEnabled && !draft.fallbackModel.trim()) {
    return { message: copy.errFallbackModel, fieldId: 'fallback-model', inAdvanced: true };
  }
  return null;
}

/** 当前草稿相对服务端记录的差异（用于「未保存」提示与保存按钮可用性）。 */
export function modelRowDirty(draft: ProviderModelDraft, record: AiModelRecord | null): boolean {
  if (!record) return true;
  const base = modelRowDraft(record);
  const keys = [
    'name',
    'modelId',
    'modelType',
    'contextWindow',
    'enabled',
    'isDefault',
    'temperature',
    'topP',
    'maxOutput',
    'maxIters',
    'timeout',
    'concurrency',
    'stream',
    'fallbackEnabled',
    'fallbackModel',
    'systemPrompt',
    'supportsVision',
    'supportsTools',
  ] as const;
  for (const key of keys) {
    if (String(draft[key]) !== String(base[key])) return true;
  }
  if (draft.reasoningLevels.join(',') !== base.reasoningLevels.join(',')) return true;
  if (draft.defaultReasoningLevel !== base.defaultReasoningLevel) return true;
  const mapKeys = new Set([...Object.keys(draft.levelMapping), ...Object.keys(base.levelMapping)]);
  for (const level of mapKeys) {
    if ((draft.levelMapping[level] || '') !== (base.levelMapping[level] || '')) return true;
  }
  return false;
}

/** 读取服务商列表：兼容 {items} 与裸数组两种响应。 */
export async function fetchProviders(): Promise<AiProviderList> {
  const res = await api.request<AiProviderList | AiProviderRecord[]>('/api/v1/ai/providers');
  if (Array.isArray(res)) return { items: res, total: res.length };
  const items = res && Array.isArray(res.items) ? res.items : [];
  const notice = res && res.migration;
  return {
    items,
    total: typeof res?.total === 'number' ? res.total : items.length,
    // 服务端只在启动期迁移带告警时下发 migration；没有告警就不显示横幅。
    migration: notice && Array.isArray(notice.warnings) && notice.warnings.length
      ? { providers: notice.providers || 0, models: notice.models || 0, warnings: notice.warnings }
      : undefined,
  };
}

/**
 * 新建服务商：服务端回 { provider, created, skipped }（create 时顺手批量加模型）。
 * 调用方要用 provider.name 做提示，也必须看到 created / skipped 的数量。
 */
export interface CreateProviderResult {
  provider: AiProviderRecord;
  created: AiModelRecord[];
  skipped: { modelId: string; reason: string }[];
}

export async function createProvider(
  draft: ProviderDraft,
  modelIds: string[] = [],
  defaults?: ProviderBatchDefaults,
): Promise<CreateProviderResult> {
  const json: Record<string, unknown> = providerPayload(draft);
  if (modelIds.length) {
    json.modelIds = modelIds;
    if (defaults) json.defaults = defaults;
  }
  const res = await api.request<CreateProviderResult>('/api/v1/ai/providers', { method: 'POST', json });
  notifyAiModelsChanged();
  return {
    provider: res.provider,
    created: Array.isArray(res?.created) ? res.created : [],
    skipped: Array.isArray(res?.skipped) ? res.skipped : [],
  };
}

export async function updateProvider(id: string, draft: ProviderDraft): Promise<AiProviderRecord> {
  const res = await api.request<AiProviderRecord>('/api/v1/ai/providers/' + encodeURIComponent(id), {
    method: 'PUT',
    json: providerPayload(draft),
  });
  notifyAiModelsChanged();
  return res;
}

export async function deleteProvider(id: string): Promise<DeleteProviderResult> {
  const res = await api.request<DeleteProviderResult>('/api/v1/ai/providers/' + encodeURIComponent(id), {
    method: 'DELETE',
  });
  notifyAiModelsChanged();
  return res;
}

export async function setProviderEnabled(record: AiProviderRecord, enabled: boolean): Promise<AiProviderRecord> {
  const res = await api.request<AiProviderRecord>('/api/v1/ai/providers/' + encodeURIComponent(record.id), {
    method: 'PUT',
    json: { enabled },
  });
  notifyAiModelsChanged();
  return res;
}

export async function testProvider(id: string): Promise<ProviderProbeResult> {
  return api.request<ProviderProbeResult>('/api/v1/ai/providers/' + encodeURIComponent(id) + '/test', {
    method: 'POST',
    json: {},
  });
}

export async function fetchProviderModels(id: string): Promise<ProviderRemoteModels> {
  const res = await api.request<ProviderRemoteModels>(
    '/api/v1/ai/providers/' + encodeURIComponent(id) + '/fetch-models',
    { method: 'POST', json: {} },
  );
  return { items: Array.isArray(res?.items) ? res.items : [], source: res?.source };
}

export async function addProviderModels(
  providerId: string,
  modelIds: string[],
  defaults?: ProviderBatchDefaults,
): Promise<ProviderBatchResult> {
  const json: Record<string, unknown> = { modelIds };
  if (defaults) json.defaults = defaults;
  const res = await api.request<ProviderBatchResult>(
    '/api/v1/ai/providers/' + encodeURIComponent(providerId) + '/models/batch',
    { method: 'POST', json },
  );
  notifyAiModelsChanged();
  return {
    created: Array.isArray(res?.created) ? res.created : [],
    skipped: Array.isArray(res?.skipped) ? res.skipped : [],
  };
}

/** 批量目录查询的单个等待上限：目录离线 / 未就绪时不让「添加模型」卡住，超时即回落到预设。 */
const CATALOG_LOOKUP_TIMEOUT_MS = 2500;
const CATALOG_RULES = { buildCatalogPatch, parseMaxOutputTokens };

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error('catalog lookup timeout')), ms);
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (err) => {
        window.clearTimeout(timer);
        reject(err);
      },
    );
  });
}

/**
 * 批量添加前给每个模型算默认值（WHTEST-1015：目录自动填充）：
 * 并查 models.dev，命中则用推荐覆盖服务商预设，再按默认值分组（一组一次批量请求）。
 * 未命中 / 超时 / 离线一律回落到预设，绝不因为目录不可用而加不了模型。
 */
export async function resolveBatchGroups(
  modelIds: readonly string[],
  providerKey: string,
  preset?: ProviderBatchDefaults,
): Promise<{ groups: BatchGroup[]; catalogHits: number }> {
  const results = await Promise.all(
    modelIds.map(async (modelId) => {
      try {
        return await withTimeout(lookupModelCatalog(modelId, providerKey), CATALOG_LOOKUP_TIMEOUT_MS);
      } catch {
        return null;
      }
    }),
  );
  const defaultsById = new Map<string, ProviderBatchDefaults>();
  let catalogHits = 0;
  modelIds.forEach((modelId, index) => {
    const result = results[index];
    if (result && result.found) {
      catalogHits += 1;
      defaultsById.set(modelId, catalogBatchDefaults(result, preset, CATALOG_RULES));
    }
  });
  return {
    groups: groupByDefaults(modelIds, (modelId) => defaultsById.get(modelId)),
    catalogHits,
  };
}

/** 单个模型（手动填模型 ID）：走兼容写接口，带 providerId 即挂到该服务商。 */
export async function createProviderModel(providerId: string, draft: ProviderModelDraft): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>('/api/v1/ai/models', {
    method: 'POST',
    json: providerModelPayload(providerId, draft),
  });
  notifyAiModelsChanged();
  return res;
}

export async function updateProviderModel(
  providerId: string,
  modelId: string,
  draft: ProviderModelDraft,
): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>('/api/v1/ai/models/' + encodeURIComponent(modelId), {
    method: 'PUT',
    json: providerModelPayload(providerId, draft),
  });
  notifyAiModelsChanged();
  return res;
}

export async function setProviderModelEnabled(
  providerId: string,
  record: AiModelRecord,
  enabled: boolean,
): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>('/api/v1/ai/models/' + encodeURIComponent(record.id), {
    method: 'PUT',
    json: { providerId, enabled },
  });
  notifyAiModelsChanged();
  return res;
}

/**
 * 设为默认模型（WHTEST-1229）：沿用模型的部分更新接口，只带 providerId 与 isDefault。
 * 服务端保证同类型（对话 / 向量）默认唯一——会清掉上一个默认；停用的模型不落默认位且不报错，
 * 调用方按返回记录的 isDefault 判断是否生效，并重新拉取列表让行与服务商的高亮一起更新。
 */
export async function setProviderModelDefault(
  providerId: string,
  record: AiModelRecord,
): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>('/api/v1/ai/models/' + encodeURIComponent(record.id), {
    method: 'PUT',
    json: setModelDefaultPayload(providerId),
  });
  notifyAiModelsChanged();
  return res;
}

export async function deleteProviderModel(id: string): Promise<DeleteModelResult> {
  const res = await api.request<DeleteModelResult>('/api/v1/ai/models/' + encodeURIComponent(id), {
    method: 'DELETE',
  });
  notifyAiModelsChanged();
  return res;
}

export async function testProviderModel(id: string): Promise<ModelTestResult> {
  return api.request<ModelTestResult>('/api/v1/ai/models/' + encodeURIComponent(id) + '/test', {
    method: 'POST',
  });
}

/** 「测试工具调用」：带 1 个 dummy tool 的最小请求，验证网关是否支持 tools 参数；失败时回显上游响应体。 */
export async function testProviderModelTools(id: string): Promise<ModelTestResult> {
  return api.request<ModelTestResult>('/api/v1/ai/models/' + encodeURIComponent(id) + '/test-tools', {
    method: 'POST',
  });
}

/** 接口异常 → 当前语言的可读文案：已知码本地化，未知码回退服务端 message。 */
export function providerErrorOf(error: unknown, language: Language): string {
  const code = error instanceof ApiError ? error.code : undefined;
  const message = error instanceof Error && error.message ? error.message : '';
  return providerErrorText(code, message, language);
}

