/**
 * API 密钥页的唯一数据入口：四条管理接口都经 lib/api（token / 401 兜底），响应在边界归一化后才进组件状态。
 * 管理路由登录即可（个人凭据，无权限点），且 Bearer 令牌调它们一律 403（令牌不能管令牌）。
 */
import { api, ApiError } from '../../../../lib/api';
import type { Language } from '../../../../host';
import {
  normalizeApikeyCreated,
  normalizeApikeyList,
  normalizeApikeyRecord,
  normalizeApikeyScopes,
  ownValue,
} from './ApiKeyManagement.types';
import type { ApikeyCreated, ApikeyDraft, ApikeyRecord, ApikeyScope } from './ApiKeyManagement.types';

const BASE = '/api/v1/api-keys';
const enc = encodeURIComponent;

export const apikeyApi = {
  list(): Promise<ApikeyRecord[]> {
    return api.request<unknown>(BASE).then(normalizeApikeyList);
  },
  /** 可授予范围目录（单一事实源在 packages/contracts 的 API_KEY_GRANTABLE_SCOPES）。 */
  scopes(): Promise<ApikeyScope[]> {
    return api.request<unknown>(`${BASE}/scopes`).then(normalizeApikeyScopes);
  },
  /** 响应里的 rawToken 是明文唯一一次出现；只交给弹窗展示，不进任何列表 / 缓存。 */
  create(draft: ApikeyDraft): Promise<ApikeyCreated> {
    return api.request<unknown>(BASE, { method: 'POST', json: draft }).then(normalizeApikeyCreated);
  },
  /** 撤销 = DELETE：服务端直接删行（同 GitLab 令牌），列表里不再有它；行已不在（重复撤销）回 404 api_key_not_found。 */
  revoke(id: string): Promise<ApikeyRecord> {
    return api.request<unknown>(`${BASE}/${enc(id)}`, { method: 'DELETE' }).then(normalizeApikeyRecord);
  },
};

const APIKEY_ERROR_COPY: Record<
  Language,
  {
    codes: Record<string, string>;
    s403: string;
    s401: string;
    httpFallback: (status: number) => string;
    network: string;
    fallback: string;
  }
> = {
  zh: {
    codes: {
      api_key_management_forbidden: '不能用 API Key 管理 API Key，请用登录会话操作。',
      invalid_api_key_name: '名称需为 1-64 个字符，且不能包含控制字符。',
      invalid_api_key_scopes: '范围至少勾选一个，且只能是目录里列出的权限点。',
      invalid_api_key_expiry: '有效期需为 1-365 天。',
      insufficient_privilege: '不能授予你自己没有的权限范围。',
      api_key_limit_reached: '每个用户最多保留 20 个有效令牌，请先撤销不用的令牌。',
      api_key_not_found: '令牌已不存在，请刷新后重试。',
    },
    s403: '当前账号无权执行该操作，请联系平台管理员。',
    s401: '登录已过期，请重新登录。',
    httpFallback: (status) => `请求失败（HTTP ${status}），请稍后重试。`,
    network: '网络连接失败，请检查后端服务是否可用。',
    fallback: '操作失败，请稍后重试。',
  },
  en: {
    codes: {
      api_key_management_forbidden: 'API keys cannot manage API keys. Use a signed-in session.',
      invalid_api_key_name: 'The name must be 1-64 characters without control characters.',
      invalid_api_key_scopes: 'Select at least one scope, and only scopes from the catalog.',
      invalid_api_key_expiry: 'Validity must be 1-365 days.',
      insufficient_privilege: 'You cannot grant scopes you do not hold yourself.',
      api_key_limit_reached: 'Each user may hold 20 active tokens. Revoke unused tokens first.',
      api_key_not_found: 'Token no longer exists. Refresh and try again.',
    },
    s403: 'You are not allowed to perform this action.',
    s401: 'Session expired. Please sign in again.',
    httpFallback: (status) => `Request failed (HTTP ${status}). Please try again later.`,
    network: 'Network error. Check that the backend service is reachable.',
    fallback: 'Operation failed. Please try again later.',
  },
};

/** 把接口错误映射为可读双语文案，优先按后端稳定 error.code 匹配（只认表里的自有键）。 */
export function describeApikeyError(error: unknown, language: Language = 'zh'): string {
  const copy = APIKEY_ERROR_COPY[language];
  if (error instanceof ApiError) {
    const byCode = error.code ? ownValue(copy.codes, error.code) : undefined;
    if (byCode) return byCode;
    if (error.status === 403) return copy.s403;
    if (error.status === 401) return copy.s401;
    if (error.message && error.message !== `HTTP ${error.status}`) return error.message;
    return copy.httpFallback(error.status);
  }
  if (error instanceof TypeError) return copy.network;
  if (error instanceof Error && error.message) return error.message;
  return copy.fallback;
}
