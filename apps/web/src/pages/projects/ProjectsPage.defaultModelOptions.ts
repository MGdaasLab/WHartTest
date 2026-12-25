/**
 * 项目默认对话模型的两级选择数据构建（WHTEST-1321）：
 * 一级 = 供应商（「跟随平台默认」在最前，项目私有模型与平台各供应商各自成组），
 * 二级 = 该来源下已启用的对话模型。与模型配置页「按服务商分组」同一口径（WHTEST-1322）。
 * 纯函数、零运行时依赖，apps/web/tests 的 node 测试直接驱动。
 */

/** antd Cascader 里「跟随平台默认」这一项的一级 key；它没有二级，是可直接选中的叶子。 */
export const FOLLOW_GLOBAL_MODEL_KEY = '__follow_global__';

/** 项目私有模型分组的固定 key（与平台供应商 key 用不同前缀隔离，不会与模型 id 撞名）。 */
const PROJECT_GROUP_KEY = '__project_models__';

export interface DefaultModelCandidate {
  id: string;
  name: string;
  modelId: string;
  provider?: string | null;
  providerId?: string | null;
  providerName?: string | null;
  enabled?: boolean;
  modelType?: string;
}

export interface DefaultModelCascaderNode {
  value: string;
  label: string;
  disabled?: boolean;
  children?: DefaultModelCascaderNode[];
}

/** 叶子文案：同名模型可挂在不同供应商下并存，带上服务商身份便于区分（沿用 WHTEST-1321 的原口径）。 */
export function defaultModelLeafLabel(model: DefaultModelCandidate): string {
  const provider = (model.providerName || model.provider || '').trim();
  const base = `${model.name} (${model.modelId})`;
  return provider ? `${base} · ${provider}` : base;
}

function providerGroupOf(model: DefaultModelCandidate): { key: string; label: string } {
  const id = (model.providerId || '').trim();
  const name = (model.providerName || '').trim();
  const key = (model.provider || '').trim();
  return { key: id || name || key, label: name || key };
}

function leaf(model: DefaultModelCandidate, suffix = ''): DefaultModelCascaderNode {
  return {
    value: model.id,
    label: suffix ? `${defaultModelLeafLabel(model)} · ${suffix}` : defaultModelLeafLabel(model),
    disabled: Boolean(suffix),
  };
}

function pushModel(models: readonly DefaultModelCandidate[], node: DefaultModelCascaderNode) {
  const children = (node.children ??= []);
  for (const model of models) {
    if (model.enabled === false || (model.modelType || 'chat') === 'embedding') continue;
    children.push(leaf(model));
  }
}

export interface DefaultModelCascaderInput {
  followGlobalLabel: string;
  projectGroupLabel: string;
  unassignedLabel: string;
  projectModels?: readonly DefaultModelCandidate[];
  platformModels?: readonly DefaultModelCandidate[];
  /** 当前默认值已不可选（被停用）时，作为禁用叶子挂回原供应商分组，避免选中项凭空消失。 */
  staleDisabledModel?: DefaultModelCandidate | null;
  disabledSuffix?: string;
}

export function buildDefaultModelCascaderOptions(
  input: DefaultModelCascaderInput,
): DefaultModelCascaderNode[] {
  const { followGlobalLabel, projectGroupLabel, unassignedLabel } = input;
  const options: DefaultModelCascaderNode[] = [
    { value: FOLLOW_GLOBAL_MODEL_KEY, label: followGlobalLabel },
  ];

  const projectModels = input.projectModels ?? [];
  const projectNode: DefaultModelCascaderNode = { value: PROJECT_GROUP_KEY, label: projectGroupLabel };
  pushModel(projectModels, projectNode);
  if (projectNode.children?.length) options.push(projectNode);

  const groups = new Map<string, DefaultModelCascaderNode>();
  for (const model of input.platformModels ?? []) {
    const { key, label } = providerGroupOf(model);
    let group = groups.get(key);
    if (!group) {
      group = { value: key, label: label || unassignedLabel };
      groups.set(key, group);
    }
  }
  for (const group of groups.values()) {
    const models = (input.platformModels ?? []).filter(
      (model) => providerGroupOf(model).key === group.value,
    );
    pushModel(models, group);
    if (group.children?.length) options.push(group);
  }

  const stale = input.staleDisabledModel;
  if (stale) {
    const { key, label } = providerGroupOf(stale);
    let group = options.find(
      (node) => node.children?.length && node.value === key,
    );
    if (!group) {
      group = { value: key, label: label || unassignedLabel, children: [] };
      options.push(group);
    }
    group.children!.push(leaf(stale, input.disabledSuffix || ''));
  }

  return options;
}

/**
 * 策略里的默认模型 id → Cascader 的路径值（[供应商, 模型]）；空值或找不到时回落「跟随平台默认」。
 */
export function defaultModelCascaderValue(
  options: readonly DefaultModelCascaderNode[],
  modelId: string,
): string[] {
  const wanted = modelId.trim();
  if (wanted) {
    for (const group of options) {
      if (group.children?.some((child) => child.value === wanted)) {
        return [group.value, wanted];
      }
    }
  }
  return [FOLLOW_GLOBAL_MODEL_KEY];
}

/** Cascader 选中值 → 策略里的默认模型 id：一级叶子是「跟随平台默认」，二级叶子才是具体模型。 */
export function defaultModelIdFromCascaderValue(values: readonly string[]): string {
  if (values.length < 2) return '';
  return values[values.length - 1] || '';
}