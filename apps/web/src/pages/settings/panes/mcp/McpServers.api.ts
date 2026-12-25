/**
 * MCP 服务接口封装（settings-mcp）。
 *
 * 全部走 lib/api 的统一封装（自动带 Bearer、401 回登录、非 2xx 抛 ApiError），
 * 这里只做路径拼装与响应归一化；路由与后端 app.py 一一对应。
 */
import type { Language } from '../../../../host/ThemeProvider';
import { ApiError, api } from '../../../../lib/api';
import {
  normalizeExternalMcpList,
  normalizeExternalMcpTest,
  normalizeExternalServer,
  normalizeOauthSaveResult,
  normalizeOauthStart,
  normalizeOauthStatus,
  normalizePlatformMcpGrant,
  normalizePlatformMcpGrantList,
  normalizePlatformMcpState,
  normalizePlatformMcpTest,
  normalizePlatformMcpToken,
  type ExternalMcpDraft,
  type ExternalMcpList,
  type ExternalMcpOauth,
  type ExternalMcpServer,
  type ExternalMcpTestResult,
  type ExternalMcpTool,
  type ItemScopeFilter,
  type McpOauthSaveResult,
  type McpOauthStartResult,
  type McpOauthTokenPayload,
  type McpTransportOption,
  type PlatformMcpGrant,
  type PlatformMcpGrantList,
  type PlatformMcpGrantScope,
  type PlatformMcpState,
  type PlatformMcpTestResult,
  type PlatformMcpTokenResult,
} from './McpServers.types';

const BASE = '/api/v1/ai/mcp';
const enc = encodeURIComponent;

export type ExternalTransportFilter = '' | McpTransportOption;
// WHTEST-1077：状态查询列表不再提供「未测试」筛选项（新建/改址后的待测状态仍可在列表展示，只是不可作为筛选条件）。
export type ExternalStatusFilter = '' | '已连接' | '连接失败';

export interface ExternalMcpQuery {
  keyword: string;
  transport: ExternalTransportFilter;
  status: ExternalStatusFilter;
  /** 可见范围筛选；缺省 / all 由服务端回当前用户可见集合（公共 + 本人私有）。 */
  scope?: ItemScopeFilter;
}

/** 过滤值 -> 后端 transport 参数原值（后端做大小写不敏感比较）。 */
const FILTER_TRANSPORT: Record<Exclude<ExternalTransportFilter, ''>, string> = {
  'streamable-http': 'HTTP',
  sse: 'SSE',
};

export const mcpServersApi = {
  listExternal(query: ExternalMcpQuery): Promise<ExternalMcpList> {
    const params = new URLSearchParams();
    const keyword = query.keyword.trim();
    if (keyword) params.set('keyword', keyword);
    if (query.transport) params.set('transport', FILTER_TRANSPORT[query.transport]);
    if (query.status) params.set('status', query.status);
    if (query.scope && query.scope !== 'all') params.set('scope', query.scope);
    const qs = params.toString();
    return api
      .request<unknown>(`${BASE}/external${qs ? `?${qs}` : ''}`)
      .then(normalizeExternalMcpList);
  },

  createExternal(draft: ExternalMcpDraft): Promise<ExternalMcpServer> {
    return api
      .request<unknown>(`${BASE}/external`, { method: 'POST', json: draft })
      .then(normalizeExternalServer);
  },

  updateExternal(serverId: string, draft: Partial<ExternalMcpDraft>): Promise<ExternalMcpServer> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}`, { method: 'PUT', json: draft })
      .then(normalizeExternalServer);
  },

  deleteExternal(serverId: string): Promise<{ deleted: string; removed: boolean }> {
    return api.request<{ deleted: string; removed: boolean }>(`${BASE}/external/${enc(serverId)}`, {
      method: 'DELETE',
    });
  },

  getExternalTools(
    serverId: string,
    refresh = false,
  ): Promise<{ serverId: string; name: string; status: string; tools: ExternalMcpTool[]; total: number }> {
    return api.request<{
      serverId: string;
      name: string;
      status: string;
      tools: ExternalMcpTool[];
      total: number;
    }>(`${BASE}/external/${enc(serverId)}/tools${refresh ? '?refresh=true' : ''}`);
  },

  toggleExternal(serverId: string, enabled: boolean): Promise<ExternalMcpServer> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/toggle`, {
        method: 'POST',
        json: { enabled },
      })
      .then(normalizeExternalServer);
  },

  testExternal(serverId: string): Promise<ExternalMcpTestResult> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/test`, { method: 'POST' })
      .then(normalizeExternalMcpTest);
  },

  /** 生成 OAuth 授权链接（契约 §4.1）；forceManual 仅调试降级路径。 */
  startOauth(serverId: string, forceManual = false): Promise<McpOauthStartResult> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/oauth/start`, {
        method: 'POST',
        json: forceManual ? { forceManual: true } : {},
      })
      .then(normalizeOauthStart);
  },

  /** 降级路径二：粘贴回调 code（或整条回调 URL）换取令牌（契约 §4.3）。 */
  exchangeCode(
    serverId: string,
    code: string,
    redirectUri?: string | null,
  ): Promise<McpOauthSaveResult> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/oauth/exchange`, {
        method: 'POST',
        json: redirectUri ? { code, redirectUri } : { code },
      })
      .then(normalizeOauthSaveResult);
  },

  /** 降级路径一：直接保存访问令牌（契约 §4.4，响应不回显令牌）。 */
  saveToken(serverId: string, payload: McpOauthTokenPayload): Promise<McpOauthSaveResult> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/oauth/token`, {
        method: 'POST',
        json: payload,
      })
      .then(normalizeOauthSaveResult);
  },

  /** 读取授权状态（契约 §4.5）；未授权时返回 authorized=false 的空对象。 */
  getOauthStatus(serverId: string): Promise<ExternalMcpOauth> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/oauth/status`)
      .then(normalizeOauthStatus);
  },

  /** 断开授权（契约 §4.6）：清除令牌与 state，保留授权服务器信息。 */
  disconnectOauth(serverId: string): Promise<McpOauthSaveResult> {
    return api
      .request<unknown>(`${BASE}/external/${enc(serverId)}/oauth/disconnect`, { method: 'POST' })
      .then(normalizeOauthSaveResult);
  },

  getPlatform(): Promise<PlatformMcpState> {
    return api.request<unknown>(`${BASE}/platform`).then(normalizePlatformMcpState);
  },

  /** 轮换平台 MCP 访问令牌：响应里的 rawToken 只在这里出现一次。 */
  regeneratePlatformToken(): Promise<PlatformMcpTokenResult> {
    return api
      .request<unknown>(`${BASE}/platform/regenerate-token`, { method: 'POST' })
      .then(normalizePlatformMcpToken);
  },

  togglePlatform(enabled: boolean): Promise<PlatformMcpState> {
    return api
      .request<unknown>(`${BASE}/platform/toggle`, {
        method: 'POST',
        json: { enabled },
      })
      .then(normalizePlatformMcpState);
  },

  togglePlatformTool(toolName: string, exposed: boolean): Promise<PlatformMcpState> {
    return api
      .request<unknown>(`${BASE}/platform/tools/${enc(toolName)}/toggle`, {
        method: 'POST',
        json: { enabled: exposed },
      })
      .then(normalizePlatformMcpState);
  },

  togglePlatformTools(toolNames: string[], exposed: boolean): Promise<PlatformMcpState> {
    return api
      .request<unknown>(`${BASE}/platform/tools/toggle`, {
        method: 'POST',
        json: { toolNames, enabled: exposed },
      })
      .then(normalizePlatformMcpState);
  },

  testPlatform(): Promise<PlatformMcpTestResult> {
    return api
      .request<unknown>(`${BASE}/platform/test`, { method: 'POST' })
      .then(normalizePlatformMcpTest);
  },

  listPlatformGrants(scope: PlatformMcpGrantScope = 'mine'): Promise<PlatformMcpGrantList> {
    return api
      .request<unknown>(`${BASE}/platform/grants?scope=${enc(scope)}`)
      .then(normalizePlatformMcpGrantList);
  },

  deletePlatformGrant(grantId: string): Promise<{ ok: boolean; deleted: string }> {
    return api
      .request<{ ok?: boolean; deleted?: string }>(`${BASE}/platform/grants/${enc(grantId)}/permanent`, {
        method: 'DELETE',
      })
      .then((res) => ({
        ok: res.ok !== false,
        deleted: res.deleted || grantId,
      }));
  },

  updatePlatformGrant(
    grantId: string,
    payload: { scope: string; allowedTools: string[] },
  ): Promise<{ ok: boolean; item: PlatformMcpGrant }> {
    return api
      .request<{ ok?: boolean; item?: unknown }>(`${BASE}/platform/grants/${enc(grantId)}`, {
        method: 'PATCH',
        json: payload,
      })
      .then((res) => ({
        ok: res.ok !== false,
        item: normalizePlatformMcpGrant(res.item),
      }));
  },

  revokePlatformGrant(grantId: string): Promise<{ ok: boolean; item: PlatformMcpGrant }> {
    return api
      .request<{ ok?: boolean; item?: unknown }>(`${BASE}/platform/grants/${enc(grantId)}`, {
        method: 'DELETE',
      })
      .then((res) => ({
        ok: res.ok !== false,
        item: normalizePlatformMcpGrant(res.item),
      }));
  },
};

/** 行内可见范围开关被拒（403 public_item_forbidden）的双语提示；无管理权限那一行的禁用 title 用同一句。 */
export const MCP_SCOPE_FORBIDDEN_COPY = {
  zh: '仅管理员可修改可见范围',
  en: 'Only administrators can change visibility',
} satisfies Record<Language, string>;

const MCP_ERROR_COPY = {
  publicItemForbidden: {
    zh: '仅管理员可创建或修改公共 MCP 服务，请改为私有。',
    en: 'Only administrators can create or modify public MCP servers. Choose Private instead.',
  },
  scopeForbidden: MCP_SCOPE_FORBIDDEN_COPY,
  notFound: {
    zh: '目标 MCP 服务不存在或已被删除',
    en: 'MCP server not found or already removed',
  },
  /* WHTEST-974：403 / 401 / 409 / 网络回落全部走双语词典，英文界面不再回显中文静态文案。 */
  forbidden: {
    zh: '没有权限执行该操作',
    en: 'You do not have permission to perform this action',
  },
  unauthorized: {
    zh: '登录状态已失效，请重新登录后再试',
    en: 'Your session has expired. Sign in again and retry',
  },
  conflict: {
    zh: '当前状态不允许该操作',
    en: 'The current state does not allow this action',
  },
  network: {
    zh: '请求失败，请检查网络后重试',
    en: 'Request failed. Check your network and retry',
  },
} satisfies Record<string, Record<Language, string>>;

/** 带状态码的错误模板（zh / en 对称，WHTEST-974）。 */
const MCP_ERROR_STATUS_COPY = {
  serverError: {
    zh: (status: number) => `服务端异常（${status}），请稍后重试`,
    en: (status: number) => `Server error (${status}). Try again later`,
  },
  requestFailed: {
    zh: (status: number) => `请求失败（${status}）`,
    en: (status: number) => `Request failed (${status})`,
  },
} satisfies Record<string, Record<Language, (status: number) => string>>;

/** 把接口异常翻译成可读文案（全部静态文案 zh / en 对称；服务端动态 message 原样附注）。 */
export function describeMcpError(error: unknown, language: Language = 'zh'): string {
  if (error instanceof ApiError) {
    if (error.code === 'public_item_forbidden') return MCP_ERROR_COPY.publicItemForbidden[language];
    if (error.status === 403) {
      const base = MCP_ERROR_COPY.forbidden[language];
      const detail = error.message && error.message !== 'HTTP 403' ? error.message : '';
      if (!detail) return base;
      return language === 'en' ? `${base} (${detail})` : `${base}（${detail}）`;
    }
    if (error.status === 401) return MCP_ERROR_COPY.unauthorized[language];
    if (error.status === 404) return MCP_ERROR_COPY.notFound[language];
    if (error.status === 409) return error.message || MCP_ERROR_COPY.conflict[language];
    if (error.status >= 500) return MCP_ERROR_STATUS_COPY.serverError[language](error.status);
    return error.message || MCP_ERROR_STATUS_COPY.requestFailed[language](error.status);
  }
  if (error instanceof Error && error.message) return error.message;
  return MCP_ERROR_COPY.network[language];
}

/** 行内可见范围开关的失败文案：public_item_forbidden 说「仅管理员可修改可见范围」（不带「请改为私有」），其余沿用 describeMcpError。 */
export function describeMcpScopeError(error: unknown, language: Language = 'zh'): string {
  if (error instanceof ApiError && error.code === 'public_item_forbidden') {
    return MCP_ERROR_COPY.scopeForbidden[language];
  }
  return describeMcpError(error, language);
}
