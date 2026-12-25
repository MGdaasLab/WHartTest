import type { AiModelRecord, CustomHeaderEntry } from './ModelConfigApi';
import type { AiProviderRecord, ProviderDraft } from './ProviderApi';

/**
 * 服务商池的纯规则层：分组、写请求体与服务商校验都在这里，零运行时依赖
 * （只 import type），apps/web/tests 的 node 测试可以直接驱动；
 * 取数在 ProviderApi.ts，页面状态在 ProviderUsePool.ts。
 */

/**
 * 由服务商名称派生出适合作为标识的英文串（新建「自定义」服务商时跟随名称自动生成）：
 * 保留 ASCII 字母 / 数字 / . _ -，其余字符（空白、中文、符号）归一成 '-' 分隔，
 * 连续及首尾的分隔合并去除；结果为空回退 'custom'。保留原有大小写
 * （my-provider → my-provider，My Provider → My-Provider）。
 */
export function deriveProviderKeyFromName(name: string): string {
  const cleaned = String(name ?? '')
    .trim()
    .replace(/[^A-Za-z0-9._-]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^[-._]+|[-._]+$/g, '');
  return cleaned || 'custom';
}

/** 按服务商分组模型行（保持服务商顺序；无 providerId 的历史记录落到「未归属」组）。 */
export interface ModelGroup<T = AiModelRecord> {
  providerId: string;
  providerName: string;
  models: T[];
}

export function groupModelsByProvider(
  models: AiModelRecord[],
  providers: AiProviderRecord[],
  fallbackName: string,
): ModelGroup[] {
  const groups: ModelGroup[] = providers.map((provider) => ({
    providerId: provider.id,
    providerName: provider.name,
    models: [],
  }));
  const byId = new Map(groups.map((group) => [group.providerId, group]));
  const known = new Set(byId.keys());
  models.forEach((model) => {
    const providerId = model.providerId || '';
    const group = known.has(providerId) ? byId.get(providerId) : undefined;
    if (group) {
      group.models.push(model);
      return;
    }
    // 未归属的历史记录按「服务商 id（没有就用名字）」聚成一组，避免同一来源裂成多张卡片。
    const key = providerId || model.providerName || model.provider || fallbackName;
    const existing = byId.get(key);
    if (existing) {
      existing.models.push(model);
      return;
    }
    const orphan: ModelGroup = {
      providerId,
      providerName: model.providerName || model.provider || fallbackName,
      models: [model],
    };
    groups.push(orphan);
    byId.set(key, orphan);
    if (providerId) known.add(providerId);
  });
  return groups;
}

/**
 * WHTEST-1324: 默认模型始终排在该服务商分组的第一位（组内稳定排序，其余相对顺序不变）。
 */
export function sortModelsDefaultFirst<T extends { isDefault?: boolean | null }>(
  models: readonly T[],
): T[] {
  return [...models].sort(
    (a, b) => Number(Boolean(b.isDefault)) - Number(Boolean(a.isDefault)),
  );
}

/**
 * WHTEST-1322: 按『服务商身份』分组——providerId 优先，旧记录缺 id 时回落 providerName /
 * provider 键。项目编辑页此前按 provider 字符串分组：同一 providerKey（如 custom）下多个
 * 不同服务商会并进同一组，指定模型列表分类错误。保持首次出现顺序，空值归 fallbackName。
 */
export function groupModelsByProviderIdentity<
  T extends { provider: string; providerId?: string | null; providerName?: string | null },
>(
  models: readonly T[],
  fallbackName: string,
): ModelGroup<T>[] {
  const groups = new Map<string, ModelGroup<T>>();
  models.forEach((model) => {
    const providerId = (model.providerId || '').trim();
    const providerName = (model.providerName || '').trim();
    const providerKey = (model.provider || '').trim();
    const key = providerId || providerName || providerKey || fallbackName;
    const displayName = providerName || providerKey || fallbackName;
    const existing = groups.get(key);
    if (existing) {
      existing.models.push(model);
      return;
    }
    groups.set(key, { providerId: providerId || key, providerName: displayName, models: [model] });
  });
  return [...groups.values()];
}

/**
 * 只有扁平模型记录（没有服务商表）时按 provider 字符串分组（WHTEST-1264：项目编辑页的
 * 可用模型范围与模型池同款的服务商分组视图）。保持首次出现的分组顺序；provider 为空的
 * 记录落进 fallbackName 一组。分组键就是 provider 字符串本身，展示名由调用方经
 * providerKeyLabel 本地化。
 */
export function groupModelsByProviderKey<T extends { provider: string }>(
  models: readonly T[],
  fallbackName: string,
): ModelGroup<T>[] {
  const groups = new Map<string, ModelGroup<T>>();
  models.forEach((model) => {
    const key = (model.provider || '').trim() || fallbackName;
    const existing = groups.get(key);
    if (existing) {
      existing.models.push(model);
      return;
    }
    groups.set(key, { providerId: key, providerName: key, models: [model] });
  });
  return [...groups.values()];
}

/**
 * 模块路由里一条模型的取值（WHTEST-1242）：同名模型可以挂在不同服务商下并存，模型名不再能唯一确定一条记录。
 * 名称在这一类模型里唯一时仍存模型名（接口与快捷对话设置页按名称回显的既有口径不变）；
 * 有重名时改存记录 ID——服务端解析路由值的顺序是「记录 ID 精确命中 → 名称 / 上游模型 ID」，
 * 按 ID 点名的那条路由绝不会落到别的服务商下的同名模型上。
 */
export function routingModelValue(model: AiModelRecord, models: readonly AiModelRecord[]): string {
  return sameNameModels(model, models).length > 1 ? model.id : model.name;
}

/**
 * 服务端已存的路由值（模型名或记录 ID，旧数据只有模型名）→ 下拉里对应的选项值。
 * 池里已经没有这个模型时返回空串（= 跟随默认），不凭空造出一个待保存的改动。
 */
export function routingSelectionValue(selected: string | null | undefined, models: readonly AiModelRecord[]): string {
  const model = routingModelOf(selected, models);
  return model ? routingModelValue(model, models) : '';
}

/**
 * 路由的回显文案：路由值 → 模型名；同名模型并存时带上服务商名才分得清是哪一条。
 * 不是池内模型的值（如「未配置模型」占位、已删除模型的旧路由）原样返回。
 */
export function routingModelLabel(value: string | null | undefined, models: readonly AiModelRecord[]): string {
  const raw = String(value || '').trim();
  const model = routingModelOf(raw, models);
  if (!model) return raw;
  const provider = model.providerName || model.provider || '';
  return provider && sameNameModels(model, models).length > 1 ? ''.concat(model.name, ' · ', provider) : model.name;
}

function sameNameModels(model: AiModelRecord, models: readonly AiModelRecord[]): AiModelRecord[] {
  const key = model.name.trim().toLowerCase();
  return models.filter((item) => item.name.trim().toLowerCase() === key);
}

/** 路由解析用得到的模型字段：模型池页的记录与未经加工的接口响应（快捷对话设置页）都满足。 */
export interface RoutingModelLike {
  id?: unknown;
  name?: unknown;
  modelId?: unknown;
  enabled?: unknown;
}

/**
 * 路由值 → 模型记录，与服务端 resolve_module_model 同一顺序：记录 ID 精确命中优先；否则按名称 / 上游模型 ID
 * （都不区分大小写）找，命中多条时取第一个可用的——只点名了名称的路由本来就分不出重名的那几条。
 * 模块路由面板与快捷对话设置页共用这一处（WHTEST-1242：同名模型并存后路由值可能是记录 ID）。
 */
export function routingModelOf<T extends RoutingModelLike>(
  value: string | null | undefined,
  models: readonly T[],
): T | null {
  const raw = String(value || '').trim();
  if (!raw) return null;
  const key = raw.toLowerCase();
  const byId = models.find((item) => String(item.id || '').toLowerCase() === key);
  if (byId) return byId;
  const matches = models.filter(
    (item) => String(item.name || '').toLowerCase() === key || String(item.modelId || '').toLowerCase() === key,
  );
  return matches.find((item) => Boolean(item.enabled)) ?? matches[0] ?? null;
}

export interface SkippedBatchModel {
  modelId: string;
  reason: string;
}

/** 批量添加结果提示需要的文案（PROVIDER_COPY 的一小部分，便于 node 测试直接驱动）。 */
export interface BatchNoticeCopy {
  toastModelsAdded: (created: number) => string;
  toastModelsSkipped: (created: number, notes: string) => string;
  /** 把「模型 ID 列表 + 原因」拼成一段说明：括号与分隔符中英文不同，交给文案。 */
  skipNotes: (groups: { ids: string[]; reason: string }[]) => string;
  skipReasonUpstream: string;
  skipReasonName: string;
  skipReasonOther: (code: string) => string;
}

/**
 * 批量添加的结果提示：一条都没跳过时只报添加成功的数量；有跳过时逐条列出模型 ID 与原因，
 * 并用警示色——跳过的条目必须让用户看见是哪几个、为什么，不能只给一个「跳过 N 个」。
 */
export function batchAddNotice(
  created: number,
  skipped: readonly SkippedBatchModel[],
  copy: BatchNoticeCopy,
): { tone: 'success' | 'warning'; text: string } {
  if (!skipped.length) return { tone: 'success', text: copy.toastModelsAdded(created) };
  // 同一原因的模型 ID 归成一组（保持出现顺序），一组一句说明。
  const groups: { ids: string[]; reason: string }[] = [];
  skipped.forEach((item) => {
    const reason = skipReasonText(item.reason, copy);
    const group = groups.find((entry) => entry.reason === reason);
    if (group) group.ids.push(item.modelId);
    else groups.push({ ids: [item.modelId], reason });
  });
  return { tone: 'warning', text: copy.toastModelsSkipped(created, copy.skipNotes(groups)) };
}

function skipReasonText(reason: string, copy: BatchNoticeCopy): string {
  // 原因码来自服务端响应：只认已知的两个冲突码，其余原样带出，不拿原型成员当文案。
  if (reason === 'model_upstream_conflict') return copy.skipReasonUpstream;
  if (reason === 'model_name_conflict') return copy.skipReasonName;
  return copy.skipReasonOther(reason);
}

/** 模块路由下拉的分组（按服务商分组，组内仍按模型名）。 */
export function routeModelGroups(models: AiModelRecord[]): { provider: string; models: AiModelRecord[] }[] {
  const groups = new Map<string, AiModelRecord[]>();
  models.forEach((model) => {
    const key = model.providerName || model.provider || '';
    const bucket = groups.get(key);
    if (bucket) bucket.push(model);
    else groups.set(key, [model]);
  });
  return Array.from(groups.entries()).map(([provider, items]) => ({ provider, models: items }));
}

/** 默认服务商 = 旗下有默认模型的服务商（对话 / 向量各有一个默认，WHTEST-1229）。 */
export function isDefaultProviderGroup(models: AiModelRecord[]): boolean {
  return models.some((model) => model.isDefault);
}

/**
 * 行头「设为默认」的可见条件：只对「已启用、服务商可用、还不是默认」的模型给。
 * 服务端对已停用的模型不落默认位（且不报错），所以停用的模型不给这个入口，先启用再说。
 */
export function canSetModelDefault(model: AiModelRecord, providerEnabled: boolean): boolean {
  return Boolean(model.enabled && providerEnabled && !model.isDefault);
}

/**
 * 设为默认的写请求体：走 PUT /api/v1/ai/models/{id} 的部分更新，只带 providerId 与 isDefault，
 * 不碰模型其它参数。同类型默认唯一由服务端保证（会把上一个默认清掉），
 * 所以调用方写完后必须重新拉取列表，上一个默认的标记才会一起更新。
 */
export function setModelDefaultPayload(providerId: string): { providerId: string; isDefault: true } {
  return { providerId, isDefault: true };
}

/**
 * 服务商读对象里的请求头 → 草稿行（纯规则，node 测试可直接驱动）。
 * 读对象与模型记录同一形状 customHeadersMasked = {headerName: 掩码}；
 * 名次以 customHeaderNames 为准（老行可能只有名字），拿不到掩码时用占位符。
 */
export function providerHeaderRows(record: AiProviderRecord): { key: string; maskedValue: string }[] {
  const masked = record.customHeadersMasked || {};
  const names =
    record.customHeaderNames && record.customHeaderNames.length
      ? record.customHeaderNames
      : Object.keys(masked);
  return names.map((key) => ({ key, maskedValue: masked[key] || '••••' }));
}

/** 服务商探测徽标的语义（徽标只表达可观测事实：最近一次探测结果与延迟）。 */
export function probeState(record: AiProviderRecord): 'ok' | 'error' | 'never' {
  if (record.probeStatus === 'ok' || record.probeStatus === 'error') return record.probeStatus;
  return 'never';
}

/**
 * 服务商请求头 → 写请求体形状：与模型侧 serializeHeaders 一致，{headerName: value}。
 * 空键的行不提交；重复键（忽略大小写）只留第一条。
 *
 * 空值语义：服务端对「提交了键但值为空」的行沿用已存值，对「没提交的键」则整包丢弃
 * （_normalize_model_custom_headers 只遍历提交进来的键）。所以已存但本次没重填的行
 * 必须带空值提交（否则保存一次就把它们删了），而空白新行不提交。
 */
function serializeHeaders(entries: CustomHeaderEntry[]): Record<string, string> {
  const out: Record<string, string> = {};
  const seen = new Set<string>();
  entries.forEach((entry) => {
    const name = entry.key.trim();
    if (!name || seen.has(name.toLowerCase())) return;
    const value = entry.value.trim();
    if (!value && !entry.maskedValue) return;
    seen.add(name.toLowerCase());
    out[name] = value;
  });
  return out;
}

/** 服务商写请求体：apiKey 留空即省略（沿用已存），customHeaders 整体以键值对提交。 */
export function providerPayload(draft: ProviderDraft): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    name: draft.name.trim(),
    providerKey: draft.providerKey.trim() || 'custom',
    protocol: draft.protocol,
    baseUrl: draft.baseUrl.trim(),
    enabled: draft.enabled,
  };
  const key = draft.apiKey.trim();
  if (key) payload.apiKey = key;
  else if (draft.clearApiKey) payload.clearApiKey = true;
  // 始终整体提交：服务端按提交的键集合覆盖（没提交的键等于删除），
  // 所以「删掉所有请求头」也必须以空对象提交才算数。
  payload.customHeaders = serializeHeaders(draft.customHeaders);
  return payload;
}

const HEADER_TOKEN_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$/;

export interface ProviderFieldFailure {
  message: string;
  /** 出错字段的 DOM id（弹窗据此聚焦）。 */
  fieldId: string;
}

/** 服务商保存前校验（与后端 provider 校验对齐）：名称、Base URL、请求头。 */
export function validateProviderDraft(
  draft: ProviderDraft,
  copy: {
    errProviderName: string;
    errBaseUrl: string;
    errHeaderKey: (key: string) => string;
    errHeaderDuplicate: (key: string) => string;
    errHeaderValue: (key: string) => string;
  },
): ProviderFieldFailure | null {
  if (!draft.name.trim()) return { message: copy.errProviderName, fieldId: 'pvdr-name' };
  const baseUrl = draft.baseUrl.trim();
  if (!baseUrl.startsWith('http://') && !baseUrl.startsWith('https://')) {
    return { message: copy.errBaseUrl, fieldId: 'pvdr-base-url' };
  }
  const seen: string[] = [];
  for (const entry of draft.customHeaders) {
    const key = entry.key.trim();
    const value = entry.value.trim();
    // 完全空白的行由编辑界面自己剔除，这里只校验有内容或有已存脱敏值的行。
    if (!key && !value) continue;
    if (!key || !HEADER_TOKEN_RE.test(key)) {
      return { message: copy.errHeaderKey(key || '-'), fieldId: 'pvdr-hdr-key-' + entry.id };
    }
    const norm = key.toLowerCase();
    if (seen.includes(norm)) {
      return { message: copy.errHeaderDuplicate(key), fieldId: 'pvdr-hdr-key-' + entry.id };
    }
    seen.push(norm);
    if (!value && !entry.maskedValue) {
      return { message: copy.errHeaderValue(key), fieldId: 'pvdr-hdr-val-' + entry.id };
    }
  }
  return null;
}
