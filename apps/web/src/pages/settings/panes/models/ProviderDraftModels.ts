import { api } from '../../../../lib/api';
import type { ProviderDraft, ProviderRemoteModels } from './ProviderApi';

/**
 * 新建服务商时按草稿拉取上游模型列表：服务商还没落库，只能走兼容期的草稿拉取接口
 * （PROPOSAL §4.2 保留 POST /api/v1/ai/models/fetch-models），返回值归一成服务商模型列表的形状。
 */
export async function fetchDraftProviderModels(draft: ProviderDraft): Promise<ProviderRemoteModels> {
  // 请求头与模型 / 服务商写接口同一形状：{headerName: value}。
  // 空名 / 空白新行不提交；已存但没重填的行带空值提交（服务端沿用同名的已存值）。
  const headers: Record<string, string> = {};
  draft.customHeaders.forEach((entry) => {
    const name = entry.key.trim();
    if (!name || name in headers) return;
    const value = entry.value.trim();
    if (!value && !entry.maskedValue) return;
    headers[name] = value;
  });
  const json: Record<string, unknown> = {
    vendor: draft.protocol,
    baseUrl: draft.baseUrl.trim(),
    apiKey: draft.apiKey.trim(),
  };
  // 没提请求头就整键省略：带空对象会把该服务商已存的请求头当成「全删」。
  if (Object.keys(headers).length) json.customHeaders = headers;
  if (draft.id) json.id = draft.id;
  const res = await api.request<{ models?: unknown; items?: unknown; message?: string }>(
    '/api/v1/ai/models/fetch-models',
    { method: 'POST', json },
  );
  const raw = Array.isArray(res?.items) ? res.items : Array.isArray(res?.models) ? res.models : [];
  const items = raw
    .map((item) => (typeof item === 'string' ? { modelId: item } : (item as { modelId?: string; name?: string })))
    .filter((item) => Boolean(item && item.modelId))
    .map((item) => ({ modelId: String(item.modelId), name: item.name }));
  return { items };
}
