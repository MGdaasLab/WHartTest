/**
 * 模型单次输出 Token、超时、并发与窗口解析规则（零运行时依赖叶子模块）：
 * 与服务端 `wharttest_services.ai_gateway.common` 严格镜像。
 */

export const DEFAULT_MAX_OUTPUT_TOKENS = 8192;
export const MAX_OUTPUT_TOKENS_CEILING = 10_000_000;
export const MIN_MODEL_TIMEOUT_SECONDS = 5;
export const MAX_MODEL_TIMEOUT_SECONDS = 3600;
export const MIN_MODEL_CONCURRENCY = 1;
export const MAX_MODEL_CONCURRENCY = 1024;
export const MAX_MODEL_SYSTEM_PROMPT_CHARS = 100_000;
/**
 * 「每轮最大步数」（maxIters）：主会话一个回合允许的最大「推理 + 工具调用」步数。
 * 范围与服务端 `wharttest_services.ai_gateway.common._parse_model_max_iters` 严格镜像；缺省值镜像对话侧 `MAX_AGENT_ITERS`。
 * WHTEST-1218 调整 WHTEST-1050 口径（缺省 80、范围 1–200）：缺省 10,000、范围 1–100,000。
 * 单轮时长不由步数约束：步数上限放大后，实际上主要由回合级 wall-clock 兜底
 * （WHARTTEST_TURN_TIMEOUT_SECONDS，缺省 900 秒）约束。
 */
export const DEFAULT_MODEL_MAX_ITERS = 10_000;
export const MIN_MODEL_MAX_ITERS = 1;
export const MAX_MODEL_MAX_ITERS = 100_000;

const TOKEN_SHORTHAND_RE = /^\s*([0-9]+(?:\.[0-9]+)?)\s*([KkMm]?)\s*$/;

/** 解析上下文窗口（如 128K / 1M / 2M）为整数 Token，无法解析时返回 null。 */
export function parseContextWindowTokens(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const match = TOKEN_SHORTHAND_RE.exec(trimmed);
  if (!match) return null;
  const [, numPart, unitRaw] = match;
  const unit = unitRaw.toUpperCase();
  if (!unit && numPart.includes('.')) return null;
  const num = Number(numPart);
  if (!Number.isFinite(num) || num <= 0) return null;
  const scale = unit === 'M' ? 1_000_000 : unit === 'K' ? 1000 : 1;
  return Math.round(num * scale);
}

/** 计算当前草稿允许的最大输出 Token 上限（仅受上下文窗口与全局安全上限约束，不写死服务商/模型上限）。 */
export function resolveDraftMaxOutputCeiling(draft: { contextWindow: string }): number {
  const ctxTokens = parseContextWindowTokens(draft.contextWindow);
  if (ctxTokens !== null && ctxTokens > 0) {
    return Math.min(ctxTokens, MAX_OUTPUT_TOKENS_CEILING);
  }
  return MAX_OUTPUT_TOKENS_CEILING;
}

/** 解析最大输出 Token（支持整数如 128000 或简写如 128K / 1M），非法返回 null。 */
export function parseMaxOutputTokens(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return DEFAULT_MAX_OUTPUT_TOKENS;
  const match = TOKEN_SHORTHAND_RE.exec(trimmed);
  if (!match) return null;
  const [, numPart, unitRaw] = match;
  const unit = unitRaw.toUpperCase();
  if (!unit && numPart.includes('.')) return null;
  const num = Number(numPart);
  if (!Number.isFinite(num) || num <= 0) return null;
  const scale = unit === 'M' ? 1_000_000 : unit === 'K' ? 1000 : 1;
  const value = Math.round(num * scale);
  if (value < 1 || value > MAX_OUTPUT_TOKENS_CEILING) return null;
  return value;
}

/** 展示最大输出 Token：整千/整百万值显示为 128K / 1M，其余保留原整数（如 16384）。 */
export function formatMaxOutputTokens(value: number): string {
  if (value >= 1_000_000 && value % 1_000_000 === 0) return `${value / 1_000_000}M`;
  if (value >= 1000 && value % 1000 === 0) return `${value / 1000}K`;
  return String(value);
}

export interface ModelMaxItersParse {
  /** 合法整数；留空为 null（= 沿用系统默认 DEFAULT_MODEL_MAX_ITERS，服务端存 null）。 */
  value: number | null;
  /** false 表示不是 1–100,000 的整数（0、负数、超出范围、小数或非数字）。 */
  valid: boolean;
}

/** 解析「每轮最大步数」输入：留空合法并返回 null；其余只接受 1–100,000 的整数。 */
export function parseModelMaxIters(raw: string): ModelMaxItersParse {
  const trimmed = raw.trim();
  if (!trimmed) return { value: null, valid: true };
  if (!/^[+-]?\d+$/.test(trimmed)) return { value: null, valid: false };
  const value = Number(trimmed);
  if (value < MIN_MODEL_MAX_ITERS || value > MAX_MODEL_MAX_ITERS) return { value: null, valid: false };
  return { value, valid: true };
}

export type CatalogTrackedField =
  | 'contextWindow'
  | 'maxOutput'
  | 'modelType'
  | 'supportsVision'
  | 'supportsTools'
  | 'reasoningLevels';

export interface CatalogDraftSlice {
  contextWindow: string;
  maxOutput: string;
  modelType: 'chat' | 'embedding';
  supportsVision: boolean;
  supportsTools: boolean;
  reasoningLevels: string[];
  defaultReasoningLevel: string;
  fallbackEnabled: boolean;
  fallbackModel: string;
}

export interface ModelCatalogRecommendation {
  found: true;
  source: string;
  catalogReady: boolean;
  matchedModelId: string;
  canonicalModelId?: string;
  matchedProvider?: string;
  name?: string;
  modelType?: 'chat' | 'embedding';
  contextWindow?: string | null;
  contextTokens?: number | null;
  maxOutput?: number | null;
  supportsVision?: boolean;
  supportsTools?: boolean;
  reasoning?: boolean | null;
  reasoningLevels?: string[] | null;
  defaultReasoningLevel?: string | null;
  inputModalities?: string[];
  outputModalities?: string[];
}

export type ModelCatalogLookupResult =
  | ModelCatalogRecommendation
  | { found: false; source: string; catalogReady: boolean };

export interface CatalogSummaryLabels {
  contextSuffix: string;
  outputSuffix: string;
  visionTag: string;
  toolsTag: string;
  reasoningTag: string;
  embeddingTag: string;
}

export interface CatalogPatchResult {
  patch: Partial<CatalogDraftSlice>;
  appliedFields: CatalogTrackedField[];
}

function sameLevelList(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function sameContextWindow(current: string, recommended: string): boolean {
  const curTokens = parseContextWindowTokens(current);
  const recTokens = parseContextWindowTokens(recommended);
  if (curTokens !== null && recTokens !== null) return curTokens === recTokens;
  return current.trim().toLowerCase() === recommended.trim().toLowerCase();
}

/**
 * 计算把 `models.dev` 推荐参数应用到当前草稿的最小补丁。
 * - 传入 `touched`（新建态自动填充）时跳过用户已手动编辑过的字段；
 * - 省略 `touched`（用户主动点击「应用推荐值」）时覆盖全部可推荐字段。
 */
export function buildCatalogPatch(
  draft: CatalogDraftSlice,
  rec: ModelCatalogRecommendation,
  touched?: ReadonlySet<CatalogTrackedField>,
): CatalogPatchResult {
  const canFill = (field: CatalogTrackedField): boolean => !touched || !touched.has(field);
  const patch: Partial<CatalogDraftSlice> = {};
  const appliedFields: CatalogTrackedField[] = [];

  const targetType: 'chat' | 'embedding' =
    rec.modelType === 'embedding' || rec.modelType === 'chat' ? rec.modelType : draft.modelType;
  let effectiveType: 'chat' | 'embedding' = draft.modelType;
  if (canFill('modelType') && rec.modelType && targetType !== draft.modelType) {
    patch.modelType = targetType;
    effectiveType = targetType;
    appliedFields.push('modelType');
    if (targetType === 'embedding') {
      patch.supportsVision = false;
      patch.supportsTools = false;
      patch.reasoningLevels = [];
      patch.defaultReasoningLevel = '';
      patch.fallbackEnabled = false;
      patch.fallbackModel = '';
    }
  }

  let effectiveContextWindow = draft.contextWindow;
  const recCtx = typeof rec.contextWindow === 'string' ? rec.contextWindow.trim() : '';
  if (canFill('contextWindow') && recCtx && !sameContextWindow(draft.contextWindow, recCtx)) {
    patch.contextWindow = recCtx;
    effectiveContextWindow = recCtx;
    appliedFields.push('contextWindow');
  }

  if (effectiveType === 'chat') {
    if (canFill('maxOutput') && typeof rec.maxOutput === 'number' && Number.isFinite(rec.maxOutput) && rec.maxOutput > 0) {
      const ceiling = resolveDraftMaxOutputCeiling({ contextWindow: effectiveContextWindow });
      const targetMax = Math.max(1, Math.min(Math.round(rec.maxOutput), ceiling));
      const curMax = parseMaxOutputTokens(draft.maxOutput);
      if (curMax !== targetMax) {
        patch.maxOutput = formatMaxOutputTokens(targetMax);
        appliedFields.push('maxOutput');
      }
    }

    if (canFill('supportsVision') && typeof rec.supportsVision === 'boolean' && rec.supportsVision !== draft.supportsVision) {
      patch.supportsVision = rec.supportsVision;
      appliedFields.push('supportsVision');
    }

    if (canFill('supportsTools') && typeof rec.supportsTools === 'boolean' && rec.supportsTools !== draft.supportsTools) {
      patch.supportsTools = rec.supportsTools;
      appliedFields.push('supportsTools');
    }

    if (canFill('reasoningLevels') && Array.isArray(rec.reasoningLevels) && rec.reasoningLevels.length > 0) {
      const levels = [...rec.reasoningLevels];
      const nextDefault =
        rec.defaultReasoningLevel && levels.includes(rec.defaultReasoningLevel)
          ? rec.defaultReasoningLevel
          : levels[0];
      if (!sameLevelList(draft.reasoningLevels, levels) || draft.defaultReasoningLevel !== nextDefault) {
        patch.reasoningLevels = levels;
        patch.defaultReasoningLevel = nextDefault;
        appliedFields.push('reasoningLevels');
      }
    }
  }

  return { patch, appliedFields };
}

/** 当前草稿是否与 models.dev 推荐规格存在差异（决定编辑态/已手改态是否展示「应用推荐值」按钮）。 */
export function hasCatalogDifferences(draft: CatalogDraftSlice, rec: ModelCatalogRecommendation): boolean {
  return buildCatalogPatch(draft, rec).appliedFields.length > 0;
}

export interface MaxOutputRecommendationInput {
  modelType?: string | null;
  maxOutput?: number | null;
  recommendedMaxOutput?: number | null;
}

export interface MaxOutputOverflow {
  configured: number;
  recommended: number;
}

/**
 * 模型池里一条记录的最大输出 Token 是否超出 models.dev 推荐值（WHTEST-816）。
 * 只是提示依据、不是拦截：服务商硬上限移除后记录的 maxOutput 按配置原样发往上游，
 * 这里让管理员看见「超出推荐值」后自行决定是否到编辑器里「应用推荐值」。
 * 向量模型、目录未命中（无推荐值）或配置值不大于推荐值时返回 null。
 */
export function exceedsRecommendedMaxOutput(record: MaxOutputRecommendationInput): MaxOutputOverflow | null {
  if ((record.modelType || 'chat') !== 'chat') return null;
  const configured = record.maxOutput;
  const recommended = record.recommendedMaxOutput;
  if (typeof configured !== 'number' || !Number.isFinite(configured) || configured <= 0) return null;
  if (typeof recommended !== 'number' || !Number.isFinite(recommended) || recommended <= 0) return null;
  return configured > recommended ? { configured, recommended } : null;
}

/** 将推荐规格压缩成一行短摘要（如 "1M 上下文 · 262144 输出 · 视觉 · 工具"）。 */
export function summarizeCatalogRecommendation(
  rec: ModelCatalogRecommendation,
  labels: CatalogSummaryLabels,
): string {
  const parts: string[] = [];
  if (rec.modelType === 'embedding') {
    parts.push(labels.embeddingTag);
  }
  if (rec.contextWindow) {
    parts.push(`${rec.contextWindow} ${labels.contextSuffix}`);
  }
  if (rec.modelType !== 'embedding' && typeof rec.maxOutput === 'number' && rec.maxOutput > 0) {
    parts.push(`${formatMaxOutputTokens(rec.maxOutput)} ${labels.outputSuffix}`);
  }
  if (rec.modelType !== 'embedding' && rec.supportsVision) {
    parts.push(labels.visionTag);
  }
  if (rec.modelType !== 'embedding' && rec.supportsTools) {
    parts.push(labels.toolsTag);
  }
  if (rec.modelType !== 'embedding' && rec.reasoning) {
    parts.push(labels.reasoningTag);
  }
  return parts.join(' · ');
}

export interface DefaultModelNameInput {
  provider?: string;
  modelId?: string;
  catalogName?: string;
  existingNames?: Iterable<string>;
  fallbackBase?: string;
}

function extractModelIdShortName(rawModelId: string): string {
  const trimmed = rawModelId.trim();
  if (!trimmed) return '';
  const segments = trimmed
    .split('/')
    .map((segment) => segment.trim())
    .filter(Boolean);
  return segments.length > 0 ? segments[segments.length - 1] : trimmed;
}

/**
 * 为「新建模型」生成可读且不与现有模型重名的默认名称：
 * 优先级：models.dev 规范名 > 模型 ID 末段 > 服务商名 > 兜底名称；
 * 与 `existingNames` 大小写不敏感撞名时自动追加序号（如 `DeepSeek 2`）。
 */
export function suggestDefaultModelName(input: DefaultModelNameInput): string {
  const base =
    input.catalogName?.trim() ||
    extractModelIdShortName(input.modelId || '') ||
    input.provider?.trim() ||
    input.fallbackBase?.trim() ||
    'New Model';
  const taken = new Set<string>();
  if (input.existingNames) {
    for (const raw of input.existingNames) {
      const normalized = raw.trim().toLowerCase();
      if (normalized) taken.add(normalized);
    }
  }
  if (!taken.has(base.toLowerCase())) return base;
  for (let index = 2; index < 1000; index += 1) {
    const candidate = `${base} ${index}`;
    if (!taken.has(candidate.toLowerCase())) return candidate;
  }
  return `${base} ${Date.now().toString(36)}`;
}
