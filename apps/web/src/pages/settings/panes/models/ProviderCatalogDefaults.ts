/**
 * 批量添加模型时的默认参数（零运行时依赖的叶子模块）。
 *
 * 「新建服务商顺手多选模型」「添加模型」是按模型 ID 批量建的，没有逐个模型的表单；默认值不能一律用服务商预设
 * 拍平——否则同一个服务商下不同模型的上下文 / 输出 / 档位 / 能力全被写成预设的那一套，等于回退了 models.dev
 * 目录推荐（WHTEST-1015）。这里的规则与「新建模型」表单的自动填充同一份（ModelConfigLimits.buildCatalogPatch）：
 * 以预设为底，命中的字段用目录推荐覆盖；未命中 / 离线时原样回落到预设。
 *
 * 零运行时依赖：目录规则（buildCatalogPatch / parseMaxOutputTokens）由调用方经 rules 传入（单测直接跑 Node）。
 */
import type { CatalogDraftSlice, ModelCatalogLookupResult } from './ModelConfigLimits';
import type { buildCatalogPatch, parseMaxOutputTokens } from './ModelConfigLimits';
import type { ProviderBatchDefaults } from './ProviderApi';

/** 目录规则：与「新建模型」表单共用 ModelConfigLimits 的那一份，不在这里另写一套。 */
export interface CatalogRules {
  buildCatalogPatch: typeof buildCatalogPatch;
  parseMaxOutputTokens: typeof parseMaxOutputTokens;
}

export interface BatchGroup {
  /** 同一组模型共用的默认值；undefined = 不带 defaults（服务端按自己的缺省建）。 */
  defaults: ProviderBatchDefaults | undefined;
  modelIds: string[];
}

/** 去掉空值：不把 '' / undefined / 空数组发给服务端（服务端只认已知键，缺省即它自己的默认）。 */
function trimDefaults(raw: ProviderBatchDefaults): ProviderBatchDefaults | undefined {
  const out: ProviderBatchDefaults = {};
  if (raw.modelType) out.modelType = raw.modelType;
  if (raw.contextWindow) out.contextWindow = raw.contextWindow;
  if (typeof raw.maxOutput === 'number' && raw.maxOutput > 0) out.maxOutput = raw.maxOutput;
  if (raw.reasoningLevels && raw.reasoningLevels.length) out.reasoningLevels = [...raw.reasoningLevels];
  if (raw.defaultReasoningLevel) out.defaultReasoningLevel = raw.defaultReasoningLevel;
  if (typeof raw.supportsVision === 'boolean') out.supportsVision = raw.supportsVision;
  if (typeof raw.supportsTools === 'boolean') out.supportsTools = raw.supportsTools;
  return Object.keys(out).length ? out : undefined;
}

/** 目录查询结果 → 这个模型的批量默认值（未命中时就是预设本身）。 */
export function catalogBatchDefaults(
  result: ModelCatalogLookupResult,
  preset: ProviderBatchDefaults | undefined,
  rules: CatalogRules,
): ProviderBatchDefaults {
  const trimmed = preset ? trimDefaults(preset) : undefined;
  // 未命中：就是预设本身（没有预设则不带 defaults，交给服务端自己的缺省）。
  if (!result.found) return trimmed ?? {};
  const base: CatalogDraftSlice = {
    contextWindow: trimmed?.contextWindow || '128K',
    maxOutput: trimmed && typeof trimmed.maxOutput === 'number' ? String(trimmed.maxOutput) : '',
    modelType: trimmed?.modelType || 'chat',
    supportsVision: Boolean(trimmed?.supportsVision),
    supportsTools: trimmed?.supportsTools ?? true,
    reasoningLevels: trimmed?.reasoningLevels ? [...trimmed.reasoningLevels] : [],
    defaultReasoningLevel: trimmed?.defaultReasoningLevel || '',
    fallbackEnabled: false,
    fallbackModel: '',
  };
  const { patch } = rules.buildCatalogPatch(base, result);
  const merged: ProviderBatchDefaults = {
    modelType: patch.modelType ?? base.modelType,
    contextWindow: patch.contextWindow ?? base.contextWindow,
    // 只有目录给了推荐值或预设本来就填了输出上限才带 maxOutput：不凭空替管理员定一个数。
    maxOutput:
      patch.maxOutput !== undefined
        ? rules.parseMaxOutputTokens(patch.maxOutput) ?? undefined
        : trimmed?.maxOutput,
    reasoningLevels: patch.reasoningLevels ?? base.reasoningLevels,
    defaultReasoningLevel: patch.defaultReasoningLevel ?? base.defaultReasoningLevel,
    supportsVision: patch.supportsVision ?? base.supportsVision,
    supportsTools: patch.supportsTools ?? base.supportsTools,
  };
  return trimDefaults(merged) ?? {};
}

function defaultsKey(defaults: ProviderBatchDefaults | undefined): string {
  if (!defaults) return '';
  const parts: string[] = [];
  for (const key of Object.keys(defaults).sort()) {
    const value = (defaults as Record<string, unknown>)[key];
    parts.push(key + '=' + JSON.stringify(value ?? null));
  }
  return parts.join('|');
}

/** 按默认值把模型 ID 分组：同一次批量请求只能带一套 defaults，所以每组各发一次。 */
export function groupByDefaults(
  modelIds: readonly string[],
  defaultsOf: (modelId: string) => ProviderBatchDefaults | undefined,
): BatchGroup[] {
  const groups: BatchGroup[] = [];
  const index = new Map<string, BatchGroup>();
  for (const modelId of modelIds) {
    const defaults = defaultsOf(modelId);
    const key = defaultsKey(defaults);
    let group = index.get(key);
    if (!group) {
      group = { defaults, modelIds: [] };
      index.set(key, group);
      groups.push(group);
    }
    group.modelIds.push(modelId);
  }
  return groups;
}
