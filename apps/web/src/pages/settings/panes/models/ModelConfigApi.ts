import { api } from '../../../../lib/api';
import type { Language } from '../../../../host';
import { MODEL_EDITOR_COPY } from './ModelConfigEditorCopy';
import type { ModelCatalogLookupResult } from './ModelConfigLimits';

/**
 * 模型配置（settings-models）接口适配层。
 * 字段与 /api/v1/ai/models、/api/v1/ai/module-routing 的真实响应一一对应；
 * 不在这里伪造数据，也不做权限判断（接口自身鉴权）。
 */

export type ModelProtocol = 'openai-completions' | 'openai-responses' | 'anthropic';
export type ModelKind = 'chat' | 'embedding';

export const MODEL_PROTOCOLS: ModelProtocol[] = ['openai-completions', 'openai-responses', 'anthropic'];

export const ALL_REASONING_LEVELS: readonly string[] = [
  'off',
  'minimal',
  'low',
  'medium',
  'high',
  'xhigh',
  'max',
];

export const PROTOCOL_LABELS: Record<ModelProtocol, string> = {
  'openai-completions': 'OpenAI 兼容',
  'openai-responses': 'OpenAI Responses',
  anthropic: 'Anthropic Messages',
};

const PROTOCOL_LABELS_EN: Record<ModelProtocol, string> = {
  'openai-completions': 'OpenAI Compatible',
  'openai-responses': 'OpenAI Responses',
  anthropic: 'Anthropic Messages',
};

export function protocolLabel(protocol: ModelProtocol, lang: Language = 'zh'): string {
  return lang === 'en' ? PROTOCOL_LABELS_EN[protocol] : PROTOCOL_LABELS[protocol];
}

/** 切换协议时只改默认值，Base URL 最终仍以用户填写为准。 */
export const PROTOCOL_DEFAULTS: Record<
  ModelProtocol,
  { provider: string; baseUrl: string; contextWindow: string; levels: string[] }
> = {
  'openai-completions': {
    provider: 'DeepSeek',
    baseUrl: 'https://api.deepseek.com/v1',
    contextWindow: '128K',
    levels: ['off', 'low', 'medium', 'high'],
  },
  'openai-responses': {
    provider: 'OpenAI',
    baseUrl: 'https://api.openai.com/v1',
    contextWindow: '256K',
    levels: ['minimal', 'low', 'medium', 'high'],
  },
  anthropic: {
    provider: 'Anthropic',
    baseUrl: 'https://api.anthropic.com/v1',
    contextWindow: '200K',
    levels: ['off', 'low', 'medium', 'high', 'xhigh'],
  },
};

const LEVEL_LABELS_ZH: Record<string, string> = {
  off: '关闭',
  minimal: '极简',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '极高',
  max: '最高',
};

const LEVEL_LABELS_EN: Record<string, string> = {
  off: 'Off',
  minimal: 'Minimal',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'X-High',
  max: 'Max',
};

export function levelLabel(level: string, lang: Language = 'zh'): string {
  const dict = lang === 'en' ? LEVEL_LABELS_EN : LEVEL_LABELS_ZH;
  return dict[level] || level;
}

export function isProtocol(value: unknown): value is ModelProtocol {
  return typeof value === 'string' && (MODEL_PROTOCOLS as string[]).includes(value);
}

export interface CustomHeaderEntry {
  id: string;
  key: string;
  value: string;
  /** 编辑态来自服务端的脱敏预览；留空提交时服务端沿用原值。 */
  maskedValue?: string;
}

export interface AiModelRecord {
  id: string;
  name: string;
  provider: string;
  /** 服务端记录没有 protocol 字段，协议落在这个自由字符串上（原样回显）。 */
  vendor?: string | null;
  modelId: string;
  modelType: ModelKind | string;
  baseUrl: string;
  contextWindow: string;
  enabled: boolean;
  isDefault: boolean;
  scope?: 'platform' | 'project';
  projectId?: string;
  undecryptable?: boolean;
  reasoningLevels: string[];
  defaultReasoningLevel: string | null;
  temperature?: number;
  topP?: number;
  maxOutput?: number;
  /** models.dev 推荐的最大输出 Token（目录命中时列表接口才带）；配置值超出它只提示、不夹不拦。 */
  recommendedMaxOutput?: number;
  /** 每轮最大步数（主会话一个回合允许的最大「推理 + 工具调用」步数）；null / 缺省 = 沿用系统默认 10,000。 */
  maxIters?: number | null;
  timeout?: number;
  concurrency?: number;
  stream?: boolean;
  fallbackEnabled?: boolean;
  fallbackModel?: string | null;
  systemPrompt?: string;
  supportsVision?: boolean;
  supportsTools?: boolean;
  customHeaderNames?: string[];
  customHeadersMasked?: Record<string, string>;
  hasApiKey: boolean;
  apiKeyMasked: string;
  /** 模型池归属：所属服务商（服务商上线前的历史记录为空）。 */
  providerId?: string | null;
  providerName?: string | null;
  /** 档位映射：平台推理档位 → 上游原始参数值。 */
  levelMapping?: Record<string, string> | null;
}

export interface AiModelPool {
  items: AiModelRecord[];
  total: number;
  defaultChatModel: string;
  defaultEmbeddingModel: string;
  providers: string[];
}

export interface ModuleRoutingRow {
  module: string;
  name: string;
  description: string;
  vector: boolean;
  /** 独立配置时是模型名；同名模型并存时是记录 ID（WHTEST-1242，见 ProviderPool.routingModelValue）。跟随默认为 null。 */
  selectedModel: string | null;
  lastCalled: string;
  source: string;
  /** 独立配置时是模型名（服务端已把记录 ID 形式的路由值解析成名称）；继承默认时是默认模型名。 */
  effectiveModel: string;
  /** 同名模型并存（WHTEST-1293）：绑定已按记录 ID 固化不漂移，页面提示重新选择以确认归属。 */
  ambiguous?: boolean;
}

export interface ModuleRoutingSnapshot {
  items: ModuleRoutingRow[];
  total: number;
  independentCount: number;
  inheritedCount: number;
  summaryText: string;
}

export interface ModelTestResult {
  ok: boolean;
  realConnection?: boolean;
  model: string;
  modelId?: string;
  baseUrl: string;
  latencyMs: number;
  message: string;
}

export interface FetchModelsResult {
  ok: boolean;
  models: string[];
  total: number;
  endpoint?: string;
  latencyMs?: number;
  message: string;
}

export interface DeleteModelResult {
  deleted: string;
  name: string;
  modelType: ModelKind | string;
  /** 删除的是否为该类型的默认模型；为 true 时看 promotedDefaultModel / 默认字段判断新默认。 */
  wasDefault: boolean;
  /** 被提升为默认的模型名；没有可提升的模型时为空串。 */
  promotedDefaultModel: string;
  remainingTotal: number;
  defaultChatModel: string;
  defaultEmbeddingModel: string;
}

export interface ReasoningPreset {
  provider: string;
  protocol?: string;
  modelId: string;
  baseUrl: string;
  contextWindow?: string;
  defaultMaxOutput?: number;
  maxOutputLimit?: number;
  levels: string[];
  defaultLevel: string;
}

export interface AiModelDraft {
  /** 编辑态才有 id；新增为 null。 */
  id: string | null;
  protocol: ModelProtocol;
  provider: string;
  name: string;
  modelId: string;
  baseUrl: string;
  apiKey: string;
  contextWindow: string;
  modelType: ModelKind;
  enabled: boolean;
  isDefault: boolean;
  reasoningLevels: string[];
  defaultReasoningLevel: string;
  temperature: string;
  topP: string;
  maxOutput: string;
  /** 留空 = 沿用系统默认（提交 null，服务端回显 null）。 */
  maxIters: string;
  timeout: string;
  concurrency: string;
  stream: boolean;
  fallbackEnabled: boolean;
  fallbackModel: string;
  systemPrompt: string;
  supportsVision: boolean;
  supportsTools: boolean;
  customHeaders: CustomHeaderEntry[];
}

export interface DraftValidationFailure {
  message: string;
  fieldId?: string;
  inAdvanced?: boolean;
}

export const DEFAULT_ADVANCED_VALUES = {
  temperature: 0.3,
  topP: 0.95,
  maxOutput: 8192,
  timeout: 300,
  concurrency: 8,
  stream: true,
  fallbackEnabled: false,
  supportsVision: false,
  supportsTools: true,
} as const;

import {
  DEFAULT_MODEL_MAX_ITERS,
  MAX_MODEL_CONCURRENCY,
  MAX_MODEL_MAX_ITERS,
  MAX_MODEL_SYSTEM_PROMPT_CHARS,
  MAX_MODEL_TIMEOUT_SECONDS,
  MIN_MODEL_CONCURRENCY,
  MIN_MODEL_MAX_ITERS,
  MIN_MODEL_TIMEOUT_SECONDS,
  formatMaxOutputTokens,
  parseContextWindowTokens,
  parseMaxOutputTokens,
  parseModelMaxIters,
  resolveDraftMaxOutputCeiling,
} from './ModelConfigLimits';

export {
  DEFAULT_MODEL_MAX_ITERS,
  MAX_MODEL_CONCURRENCY,
  MAX_MODEL_MAX_ITERS,
  MAX_MODEL_SYSTEM_PROMPT_CHARS,
  MAX_MODEL_TIMEOUT_SECONDS,
  MIN_MODEL_CONCURRENCY,
  MIN_MODEL_MAX_ITERS,
  MIN_MODEL_TIMEOUT_SECONDS,
  formatMaxOutputTokens,
  parseContextWindowTokens,
  parseMaxOutputTokens,
  parseModelMaxIters,
  resolveDraftMaxOutputCeiling,
};

const HEADER_TOKEN_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$/;

let headerSeq = 0;

export function createHeaderEntry(key = '', value = '', maskedValue?: string): CustomHeaderEntry {
  headerSeq += 1;
  return { id: `hdr-${headerSeq}`, key, value, maskedValue };
}

/** 协议：优先读 vendor 上的标记，历史数据按 provider / Base URL 推导。 */
export function protocolOf(record: AiModelRecord): ModelProtocol {
  if (isProtocol(record.vendor)) return record.vendor;
  const base = (record.baseUrl || '').toLowerCase();
  const provider = (record.provider || '').toLowerCase();
  if (provider.includes('anthropic') || base.includes('anthropic') || base.endsWith('/messages')) return 'anthropic';
  if (base.includes('/responses')) return 'openai-responses';
  return 'openai-completions';
}

export function keySummary(record: AiModelRecord): string {
  if (record.hasApiKey && record.apiKeyMasked) return record.apiKeyMasked;
  return record.hasApiKey ? '****' : '未配置 Key';
}

export function hostOf(baseUrl: string): string {
  if (!baseUrl) return '—';
  return baseUrl.replace(/^https?:\/\//, '').replace(/\/$/, '');
}

export function contextSummary(record: AiModelRecord): string {
  return record.contextWindow ? `${record.contextWindow} 上下文` : '上下文未知';
}

export function reasoningSummary(record: AiModelRecord): string {
  if (!record.reasoningLevels.length) return '不支持推理档位';
  const level = record.defaultReasoningLevel ? levelLabel(record.defaultReasoningLevel) : '未设默认';
  return `${level} · ${record.reasoningLevels.length} 档`;
}

export function emptyDraft(protocol: ModelProtocol = 'openai-completions'): AiModelDraft {
  const preset = PROTOCOL_DEFAULTS[protocol];
  return {
    id: null,
    protocol,
    provider: preset.provider,
    name: '',
    modelId: '',
    baseUrl: preset.baseUrl,
    apiKey: '',
    contextWindow: preset.contextWindow,
    modelType: 'chat',
    enabled: true,
    isDefault: false,
    reasoningLevels: [...preset.levels],
    defaultReasoningLevel: preset.levels[1] || preset.levels[0],
    temperature: String(DEFAULT_ADVANCED_VALUES.temperature),
    topP: String(DEFAULT_ADVANCED_VALUES.topP),
    maxOutput: formatMaxOutputTokens(DEFAULT_ADVANCED_VALUES.maxOutput),
    maxIters: '',
    timeout: String(DEFAULT_ADVANCED_VALUES.timeout),
    concurrency: String(DEFAULT_ADVANCED_VALUES.concurrency),
    stream: DEFAULT_ADVANCED_VALUES.stream,
    fallbackEnabled: DEFAULT_ADVANCED_VALUES.fallbackEnabled,
    fallbackModel: '',
    systemPrompt: '',
    supportsVision: DEFAULT_ADVANCED_VALUES.supportsVision,
    supportsTools: DEFAULT_ADVANCED_VALUES.supportsTools,
    customHeaders: [],
  };
}

export function draftFromModel(record: AiModelRecord): AiModelDraft {
  const protocol = protocolOf(record);
  const modelType: ModelKind = record.modelType === 'embedding' ? 'embedding' : 'chat';
  const levels =
    modelType === 'embedding'
      ? []
      : record.reasoningLevels.length
        ? [...record.reasoningLevels]
        : [...PROTOCOL_DEFAULTS[protocol].levels];
  const maskedEntries = record.customHeadersMasked
    ? Object.entries(record.customHeadersMasked).map(([k, masked]) => createHeaderEntry(k, '', masked || '••••'))
    : (record.customHeaderNames || []).map((k) => createHeaderEntry(k, '', '••••'));

  return {
    id: record.id,
    protocol,
    provider: record.provider,
    name: record.name,
    modelId: record.modelId,
    baseUrl: record.baseUrl,
    apiKey: '',
    contextWindow: record.contextWindow,
    modelType,
    enabled: record.enabled,
    isDefault: record.isDefault,
    reasoningLevels: levels,
    defaultReasoningLevel: modelType === 'embedding' ? '' : record.defaultReasoningLevel || levels[0] || '',
    temperature: String(record.temperature ?? DEFAULT_ADVANCED_VALUES.temperature),
    topP: String(record.topP ?? DEFAULT_ADVANCED_VALUES.topP),
    maxOutput: formatMaxOutputTokens(
      modelType === 'chat'
        ? Math.min(
            record.maxOutput ?? DEFAULT_ADVANCED_VALUES.maxOutput,
            resolveDraftMaxOutputCeiling({
              contextWindow: record.contextWindow,
            }),
          )
        : (record.maxOutput ?? DEFAULT_ADVANCED_VALUES.maxOutput),
    ),
    maxIters: typeof record.maxIters === 'number' ? String(record.maxIters) : '',
    timeout: String(record.timeout ?? DEFAULT_ADVANCED_VALUES.timeout),
    concurrency: String(record.concurrency ?? DEFAULT_ADVANCED_VALUES.concurrency),
    stream: record.stream ?? DEFAULT_ADVANCED_VALUES.stream,
    fallbackEnabled: Boolean(record.fallbackEnabled),
    fallbackModel: record.fallbackModel || '',
    systemPrompt: record.systemPrompt || '',
    supportsVision: Boolean(record.supportsVision),
    supportsTools: record.supportsTools ?? (modelType !== 'embedding'),
    customHeaders: maskedEntries,
  };
}

/** 统计高级参数折叠区内与默认值不同的项数（模型能力已移至主表单，不重复计入折叠摘要）。 */
export function countCustomizedAdvanced(draft: AiModelDraft): number {
  let count = 0;
  const isChat = draft.modelType === 'chat';
  if (isChat) {
    if (Number(draft.temperature) !== DEFAULT_ADVANCED_VALUES.temperature) count += 1;
    if (Number(draft.topP) !== DEFAULT_ADVANCED_VALUES.topP) count += 1;
    if (parseMaxOutputTokens(draft.maxOutput) !== DEFAULT_ADVANCED_VALUES.maxOutput) count += 1;
    if (draft.maxIters.trim()) count += 1;
    if (draft.systemPrompt.trim()) count += 1;
  }
  if (Number(draft.timeout) !== DEFAULT_ADVANCED_VALUES.timeout) count += 1;
  if (Number(draft.concurrency) !== DEFAULT_ADVANCED_VALUES.concurrency) count += 1;
  if (draft.fallbackEnabled) count += 1;
  if (draft.customHeaders.some((item) => item.key.trim())) count += 1;
  return count;
}

function slugId(raw: string): string {
  return raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

/** 新增模型需要前端给一个稳定 id（服务端缺省会用名称小写，中文名不友好）。 */
export function newModelId(draft: AiModelDraft, existing: AiModelRecord[]): string {
  const taken = new Set(existing.map((model) => model.id));
  const base = slugId(draft.modelId) || slugId(draft.name) || 'model';
  if (!taken.has(base)) return base;
  for (let index = 2; index < 100; index += 1) {
    const candidate = `${base}-${index}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `${base}-${Date.now().toString(36)}`;
}

function serializeHeaders(entries: CustomHeaderEntry[]): Record<string, string> {
  const headers: Record<string, string> = {};
  for (const entry of entries) {
    const key = entry.key.trim();
    if (!key) continue;
    headers[key] = entry.value.trim();
  }
  return headers;
}

export function draftPayload(draft: AiModelDraft): Record<string, unknown> {
  const isEmbedding = draft.modelType === 'embedding';
  const payload: Record<string, unknown> = {
    name: draft.name.trim(),
    provider: draft.provider.trim() || PROTOCOL_DEFAULTS[draft.protocol].provider,
    vendor: draft.protocol,
    modelId: draft.modelId.trim(),
    modelType: draft.modelType,
    baseUrl: draft.baseUrl.trim(),
    contextWindow: draft.contextWindow.trim() || '128K',
    enabled: draft.enabled,
    isDefault: draft.isDefault,
    reasoningLevels: isEmbedding ? [] : draft.reasoningLevels,
    defaultReasoningLevel: isEmbedding ? null : draft.defaultReasoningLevel,
    temperature: draft.temperature.trim() === '' ? DEFAULT_ADVANCED_VALUES.temperature : Number(draft.temperature),
    topP: draft.topP.trim() === '' ? DEFAULT_ADVANCED_VALUES.topP : Number(draft.topP),
    maxOutput: parseMaxOutputTokens(draft.maxOutput) ?? DEFAULT_ADVANCED_VALUES.maxOutput,
    // 留空提交 null：服务端不写死缺省值，回合侧沿用 MAX_AGENT_ITERS；向量模型没有回合步数概念，恒为 null。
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
    customHeaders: serializeHeaders(draft.customHeaders),
  };
  const key = draft.apiKey.trim();
  // 留空表示沿用服务端已存的 Key（服务端按空值回退到 existing）。
  if (key) payload.apiKey = key;
  return payload;
}

/** 编辑器保存前校验（与后端 save_model 校验规则对齐，返回首个错误及字段位置）。 */
export function validateDraftDetail(draft: AiModelDraft, lang: Language = 'zh'): DraftValidationFailure | null {
  const copy = MODEL_EDITOR_COPY[lang] ?? MODEL_EDITOR_COPY.zh;
  if (!draft.name.trim()) return { message: copy.errName, fieldId: 'mcfg-name' };
  if (!draft.modelId.trim()) return { message: copy.errModelId, fieldId: 'mcfg-model-id' };
  const baseUrl = draft.baseUrl.trim();
  if (!baseUrl.startsWith('http://') && !baseUrl.startsWith('https://')) {
    return { message: copy.errBaseUrl, fieldId: 'mcfg-base-url' };
  }
  if (draft.modelType === 'chat' && !draft.reasoningLevels.length) {
    return { message: copy.errReasoningLevels, fieldId: 'mcfg-levels' };
  }

  if (draft.modelType === 'chat') {
    const temp = Number(draft.temperature.trim() || DEFAULT_ADVANCED_VALUES.temperature);
    if (!Number.isFinite(temp) || temp < 0 || temp > 2) {
      return { message: copy.errTemperature, fieldId: 'mcfg-temperature', inAdvanced: true };
    }
    const topP = Number(draft.topP.trim() || DEFAULT_ADVANCED_VALUES.topP);
    if (!Number.isFinite(topP) || topP <= 0 || topP > 1) {
      return { message: copy.errTopP, fieldId: 'mcfg-top-p', inAdvanced: true };
    }
    const maxOut = parseMaxOutputTokens(draft.maxOutput);
    if (maxOut === null) {
      return { message: copy.errMaxOutput, fieldId: 'mcfg-max-output', inAdvanced: true };
    }
    const ctxTokens = parseContextWindowTokens(draft.contextWindow);
    if (ctxTokens !== null && maxOut > ctxTokens) {
      return {
        message: copy.errMaxOutputExceedsContext(draft.contextWindow.trim() || formatMaxOutputTokens(ctxTokens)),
        fieldId: 'mcfg-max-output',
        inAdvanced: true,
      };
    }
    if (!parseModelMaxIters(draft.maxIters).valid) {
      return { message: copy.errMaxIters, fieldId: 'mcfg-max-iters', inAdvanced: true };
    }
    if (draft.systemPrompt.length > MAX_MODEL_SYSTEM_PROMPT_CHARS) {
      return { message: copy.errSystemPromptLength, fieldId: 'mcfg-system-prompt', inAdvanced: true };
    }
  }

  const timeoutRaw = draft.timeout.trim() || String(DEFAULT_ADVANCED_VALUES.timeout);
  const timeout = Number(timeoutRaw);
  if (!Number.isInteger(timeout) || timeout < MIN_MODEL_TIMEOUT_SECONDS || timeout > MAX_MODEL_TIMEOUT_SECONDS) {
    return { message: copy.errTimeout, fieldId: 'mcfg-timeout', inAdvanced: true };
  }

  const concRaw = draft.concurrency.trim() || String(DEFAULT_ADVANCED_VALUES.concurrency);
  const conc = Number(concRaw);
  if (!Number.isInteger(conc) || conc < MIN_MODEL_CONCURRENCY || conc > MAX_MODEL_CONCURRENCY) {
    return { message: copy.errConcurrency, fieldId: 'mcfg-concurrency', inAdvanced: true };
  }

  if (draft.fallbackEnabled && !draft.fallbackModel.trim()) {
    return { message: copy.errFallbackModel, fieldId: 'mcfg-fallback-model', inAdvanced: true };
  }

  const seenHeaders = new Set<string>();
  for (const entry of draft.customHeaders) {
    const key = entry.key.trim();
    const val = entry.value.trim();
    if (!key && !val && !entry.maskedValue) continue;
    if (!key || !HEADER_TOKEN_RE.test(key)) {
      return { message: copy.errHeaderKey(key || '(empty)'), fieldId: `mcfg-hdr-key-${entry.id}`, inAdvanced: true };
    }
    const norm = key.toLowerCase();
    if (seenHeaders.has(norm)) {
      return { message: copy.errHeaderDuplicate(key), fieldId: `mcfg-hdr-key-${entry.id}`, inAdvanced: true };
    }
    seenHeaders.add(norm);
    if (!val && !entry.maskedValue) {
      return { message: copy.errHeaderValue(key), fieldId: `mcfg-hdr-val-${entry.id}`, inAdvanced: true };
    }
  }

  return null;
}

/** 兼容旧签名：返回首个校验错误文本或 null。 */
export function validateDraft(draft: AiModelDraft, lang: Language = 'zh'): string | null {
  return validateDraftDetail(draft, lang)?.message ?? null;
}

export function describeModelError(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return '操作失败，请稍后重试';
}

export async function fetchModelPool(): Promise<AiModelPool> {
  return api.request<AiModelPool>('/api/v1/ai/models');
}

export async function fetchModuleRouting(): Promise<ModuleRoutingSnapshot> {
  return api.request<ModuleRoutingSnapshot>('/api/v1/ai/module-routing');
}

export async function saveModuleRouting(assignments: Record<string, string | null>): Promise<ModuleRoutingSnapshot> {
  return api.request<ModuleRoutingSnapshot>('/api/v1/ai/module-routing', {
    method: 'PUT',
    json: assignments,
  });
}

export const AI_MODELS_CHANGED_EVENT = 'wharttest:models-changed';

export function notifyAiModelsChanged(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(AI_MODELS_CHANGED_EVENT));
}

export function subscribeAiModelsChanged(handler: () => void): () => void {
  if (typeof window === 'undefined') return () => {};
  const listener = () => handler();
  window.addEventListener(AI_MODELS_CHANGED_EVENT, listener);
  return () => window.removeEventListener(AI_MODELS_CHANGED_EVENT, listener);
}

export async function createModel(draft: AiModelDraft, existing: AiModelRecord[]): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>('/api/v1/ai/models', {
    method: 'POST',
    json: { id: newModelId(draft, existing), ...draftPayload(draft) },
  });
  notifyAiModelsChanged();
  return res;
}

export async function updateModel(id: string, draft: AiModelDraft): Promise<AiModelRecord> {
  const res = await api.request<AiModelRecord>(`/api/v1/ai/models/${encodeURIComponent(id)}`, {
    method: 'PUT',
    json: draftPayload(draft),
  });
  notifyAiModelsChanged();
  return res;
}

export async function setModelEnabled(record: AiModelRecord, enabled: boolean): Promise<AiModelRecord> {
  // 局部更新仅提交 enabled，避免连带改写未展示的高级字段或凭据。
  const res = await api.request<AiModelRecord>(`/api/v1/ai/models/${encodeURIComponent(record.id)}`, {
    method: 'PUT',
    json: { enabled },
  });
  notifyAiModelsChanged();
  return res;
}

export async function deleteModel(id: string): Promise<DeleteModelResult> {
  const res = await api.request<DeleteModelResult>(`/api/v1/ai/models/${encodeURIComponent(id)}`, { method: 'DELETE' });
  notifyAiModelsChanged();
  return res;
}

export async function testSavedModel(id: string): Promise<ModelTestResult> {
  return api.request<ModelTestResult>(`/api/v1/ai/models/${encodeURIComponent(id)}/test`, { method: 'POST' });
}

export function buildDraftTestPayload(draft: AiModelDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    name: draft.name.trim() || draft.modelId.trim() || '未命名模型',
    provider: draft.provider.trim(),
    vendor: draft.protocol,
    modelType: draft.modelType,
    modelId: draft.modelId.trim(),
    baseUrl: draft.baseUrl.trim(),
    apiKey: draft.apiKey.trim(),
    contextWindow: draft.contextWindow.trim(),
    timeout: draft.timeout.trim() ? Number.parseInt(draft.timeout, 10) : DEFAULT_ADVANCED_VALUES.timeout,
    customHeaders: serializeHeaders(draft.customHeaders),
  };
  if (draft.modelType === 'chat') {
    payload.maxOutput = parseMaxOutputTokens(draft.maxOutput) ?? DEFAULT_ADVANCED_VALUES.maxOutput;
  }
  if (draft.id) payload.id = draft.id;
  return payload;
}

export async function testDraftModel(draft: AiModelDraft): Promise<ModelTestResult> {
  return api.request<ModelTestResult>('/api/v1/ai/models/test', {
    method: 'POST',
    json: buildDraftTestPayload(draft),
  });
}

export function buildRemoteModelsPayload(draft: AiModelDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    vendor: draft.protocol,
    baseUrl: draft.baseUrl.trim(),
    apiKey: draft.apiKey.trim(),
    customHeaders: serializeHeaders(draft.customHeaders),
  };
  if (draft.id) payload.id = draft.id;
  return payload;
}

export async function fetchRemoteModels(draft: AiModelDraft): Promise<FetchModelsResult> {
  return api.request<FetchModelsResult>('/api/v1/ai/models/fetch-models', {
    method: 'POST',
    json: buildRemoteModelsPayload(draft),
  });
}

export async function pullReasoningLevels(provider: string, modelId: string): Promise<ReasoningPreset> {
  return api.request<ReasoningPreset>('/api/v1/ai/models/pull-levels', {
    method: 'POST',
    json: { provider, modelId },
  });
}

export async function lookupModelCatalog(
  modelId: string,
  provider: string,
  signal?: AbortSignal,
): Promise<ModelCatalogLookupResult> {
  const params = new URLSearchParams();
  params.set('modelId', modelId.trim());
  if (provider.trim()) params.set('provider', provider.trim());
  return api.request<ModelCatalogLookupResult>(`/api/v1/ai/models/catalog/lookup?${params.toString()}`, {
    signal,
  });
}
