/**
 * 选模型器按服务商分组的纯规则（WHTEST-1235），零依赖：apps/web/tests 的 node 用例直接驱动。
 *
 * 分组键是服务商 id 而不是服务商名称：模型池里可以有多个同名服务商（例如都叫 GLM），
 * 按名称归并会把它们并成一组、让人以为少了模型。同名分组保留各自的模型，只用序号把组名区分开。
 * 项目私有模型（scope = project）没有模型池服务商，归到「项目私有」一组。
 */

export interface ChatPickerModelFields {
  id: string;
  name: string;
  modelId?: string;
  /** 供应商标识（服务商上线前的历史记录只有它）。 */
  provider?: string;
  providerId?: string | null;
  providerName?: string | null;
  scope?: 'platform' | 'project';
}

export interface ChatModelGroup<T extends ChatPickerModelFields> {
  /** 稳定键：服务商 id，或名称回落键，或 project:<归属>。 */
  key: string;
  /** 展示的组名（同名分组已用序号区分）。 */
  label: string;
  models: T[];
}

function groupKey(model: ChatPickerModelFields): string {
  const providerId = (model.providerId || '').trim();
  const providerKey = (model.provider || '').trim();
  const providerName = (model.providerName || '').trim();
  if (providerId) return 'id:' + providerId;
  const nameKey = providerName || providerKey || '-';
  return model.scope === 'project' ? 'project:' + nameKey : 'name:' + nameKey;
}

/**
 * 按服务商分组，保持模型列表里服务商首次出现的顺序，组内保持原顺序。
 *
 * @param models 服务端下发的可用模型（调用方已按 enabled / 对话类型筛过）。
 * @param labelFor 把供应商标识（provider key，如 custom / GLM）转成展示名的函数。
 * @param projectGroupLabel 项目私有模型那一组的组名。
 */
export function groupChatModelsByProvider<T extends ChatPickerModelFields>(
  models: readonly T[],
  labelFor: (providerKey: string) => string,
  projectGroupLabel: string,
): ChatModelGroup<T>[] {
  const groups: ChatModelGroup<T>[] = [];
  const byKey = new Map<string, ChatModelGroup<T>>();
  for (const model of models) {
    const key = groupKey(model);
    let group = byKey.get(key);
    if (!group) {
      const isProject = model.scope === 'project';
      const named = (model.providerName || '').trim() || labelFor((model.provider || '').trim());
      group = { key, label: named || (isProject ? projectGroupLabel : ''), models: [] };
      byKey.set(key, group);
      groups.push(group);
    }
    group.models.push(model);
  }
  // 同名分组不合并：第二个起加序号（与模型池里迁移生成的「GLM · 2」同一写法）。
  const seen = new Map<string, number>();
  for (const group of groups) {
    const count = (seen.get(group.label) || 0) + 1;
    seen.set(group.label, count);
    if (count > 1) group.label = group.label + ' · ' + count;
  }
  return groups;
}

/** 模型行上的副标题：上游模型 id 与展示名不同时才显示（名称可能是自动生成的序号）。 */
export function chatModelSubtitle(model: ChatPickerModelFields): string {
  const upstream = (model.modelId || '').trim();
  return upstream && upstream !== model.name ? upstream : '';
}

/**
 * 模型列表搜索（单层平铺视图的顶部搜索框）：按模型名过滤，大小写不敏感。
 * 空词（含纯空白）返回全量分组；无命中的分组整组隐藏；分组顺序与组内顺序保持不变。
 * 供 apps/web/tests 的 node 用例直接驱动，组件只装配。
 */
export function filterChatModelGroups<T extends ChatPickerModelFields>(
  groups: readonly ChatModelGroup<T>[],
  query: string,
): ChatModelGroup<T>[] {
  const normalized = query.trim().toLowerCase();
  if (!normalized) return [...groups];
  return groups
    .map((group) => ({
      ...group,
      models: group.models.filter((model) => model.name.toLowerCase().includes(normalized)),
    }))
    .filter((group) => group.models.length > 0);
}
