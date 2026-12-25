/**
 * 项目编辑页「添加供应商」的映射层（WHTEST-1264）。
 *
 * 项目私有模型的后端形态仍是「一条记录一个模型」（/api/v1/projects/{id}/models*），没有服务商实体；
 * 模型配置页同款的添加供应商表单在这里拆成 N 条项目模型草稿——协议 / 地址 / 密钥 / 请求头取供应商草稿，
 * 名称与模型 ID 取勾选的远端模型（每个勾选项落一条项目模型）。保存链路不变：调用方逐条走
 * projectModelsApi.create（密钥只写不读的红线不变，apiKey 只随创建请求提交一次）。
 * 纯函数、零运行时依赖（只 import 常量表），apps/web/tests 的 node 测试直接驱动。
 */
import { emptyDraft, type AiModelDraft } from '../settings/panes/models/ModelConfigApi';
import { PROVIDER_PRESETS } from '../settings/panes/models/ProviderCopy';
import type { ProviderDraft, ProviderRemoteModel } from '../settings/panes/models/ProviderApi';

/** 供应商展示名：预设键（DeepSeek / OpenAI / Anthropic / custom）或用户自填的服务商标识。 */
export function providerDisplayName(draft: ProviderDraft): string {
  return draft.providerKey.trim() || draft.name.trim() || 'custom';
}

/** 供应商草稿 → 远端模型拉取草稿（走项目既有 fetch-models 接口，请求头整份带上）。 */
export function providerFetchDraft(draft: ProviderDraft): AiModelDraft {
  return {
    ...emptyDraft(draft.protocol),
    protocol: draft.protocol,
    provider: providerDisplayName(draft),
    baseUrl: draft.baseUrl.trim(),
    apiKey: draft.apiKey.trim(),
    customHeaders: draft.customHeaders,
  };
}

/**
 * 供应商草稿 + 勾选的远端模型 → 项目私有模型草稿列表。
 * 上下文窗口 / 推理档位按供应商预设（custom 等没预设的回落协议默认值）；
 * 名称优先远端展示名、缺省用模型 ID；一律非默认、随供应商的启用状态。
 */
export function providerModelDrafts(
  draft: ProviderDraft,
  selected: readonly ProviderRemoteModel[],
): AiModelDraft[] {
  const provider = providerDisplayName(draft);
  const preset = PROVIDER_PRESETS.find((item) => item.key === draft.providerKey);
  const base = emptyDraft(draft.protocol);
  return selected
    .map((item) => ({ modelId: (item.modelId || '').trim(), name: (item.name || '').trim() }))
    .filter((item) => item.modelId.length > 0)
    .map((item) => ({
      ...base,
      id: null,
      protocol: draft.protocol,
      provider,
      name: item.name || item.modelId,
      modelId: item.modelId,
      baseUrl: draft.baseUrl.trim(),
      apiKey: draft.apiKey.trim(),
      contextWindow: preset ? preset.contextWindow : base.contextWindow,
      modelType: 'chat' as const,
      enabled: draft.enabled,
      isDefault: false,
      reasoningLevels: preset ? [...preset.levels] : base.reasoningLevels,
      defaultReasoningLevel: preset
        ? preset.levels[1] || preset.levels[0] || base.defaultReasoningLevel
        : base.defaultReasoningLevel,
      customHeaders: draft.customHeaders.map((entry) => ({ ...entry })),
    }));
}
