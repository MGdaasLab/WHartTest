import { APP_BASE } from '../router';

/** 登录态存储键（与静态页 / AuthProvider 共用）。 */
export const TOKEN_KEY = 'wharttest.token';

/** 个人外观偏好（按账号存 /api/v1/me/ui-prefs/appearance）写入后由宿主 ThemeProvider 监听，重新读取并生效。 */
export const PREFERENCES_CHANGED_EVENT = 'wharttest:preferences-changed';

/** 任意写请求成功后派发（detail.path 为请求路径）：全局 UI（如顶栏通知铃铛）据此立即刷新，不必等轮询。 */
export const WRITE_SUCCEEDED_EVENT = 'wharttest:write-succeeded';

/**
 * 会改变个人外观偏好的写路径。全局 system config 不在其中：外观已不是平台级配置，
 * 改系统配置（含重置）不再影响任何人的界面外观。
 */
const PREFERENCE_WRITE_PATHS = ['/api/v1/me/ui-prefs/appearance'];

function isPreferenceWrite(path: string, method: string): boolean {
  const verb = (method || 'GET').toUpperCase();
  if (verb === 'GET' || verb === 'HEAD') return false;
  const bare = path.split('?')[0].replace(/\/+$/, '') || '/';
  return PREFERENCE_WRITE_PATHS.includes(bare);
}

function notifyPreferencesChanged(path: string): void {
  if (typeof window === 'undefined') return;
  try {
    window.dispatchEvent(new CustomEvent(PREFERENCES_CHANGED_EVENT, { detail: { path } }));
  } catch {
    /* 老浏览器没有 CustomEvent 时忽略：下次刷新仍会从服务端读取 */
  }
}
export const LOGIN_PATH = `${APP_BASE}/login`;

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY) || sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

/** 清理本地登录态（会话标记 + 历史用户缓存 + 兼容的 Bearer token）。 */
export function clearSession(): void {
  try {
    localStorage.removeItem(SESSION_KEY);
    sessionStorage.removeItem(SESSION_KEY);
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem('wharttest.user');
    sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage 不可用时忽略 */
  }
}

/** 401 后回登录页，带上回跳地址；已经在登录页时不重复跳转。 */
export function redirectToLogin(): void {
  if (typeof window === 'undefined') return;
  const { pathname, search } = window.location;
  if (pathname === LOGIN_PATH || pathname.startsWith(`${LOGIN_PATH}/`)) return;
  const redirect = encodeURIComponent(`${pathname}${search}`);
  window.location.replace(`${LOGIN_PATH}?redirect=${redirect}`);
}

/** 客户端会话标记（后端 session_id；真正的会话由 HttpOnly cookie 承载）。 */
export const SESSION_KEY = 'wharttest.session';

/** 后端 SessionInfo 契约（登录 / auth/me / SSO 均返回该结构，camelCase）。 */
export interface ApiSession {
  sessionId: string;
  userId: string;
  email: string;
  displayName: string;
  role: string;
  /** 角色展示名（WHTEST-985）；role 是角色 id，展示位用 roleName。旧会话标记里可能没有。 */
  roleName?: string;
  tenantId?: string;
  permissions?: string[];
  expiresAt?: string;
  avatarUrl?: string | null;
  avatarSeed?: string;
  /** 系统初始化账号（内置初始管理员）标记：引导弹窗等初始化体验只对它开放。 */
  isInitialAccount?: boolean;
}

function parseStoredSession(raw: string | null): ApiSession | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as ApiSession;
    if (!parsed || typeof parsed.sessionId !== 'string' || !parsed.sessionId) return null;
    if (parsed.expiresAt) {
      const expires = Date.parse(parsed.expiresAt);
      if (!Number.isNaN(expires) && expires <= Date.now()) return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

/** 读取本地会话标记（过期的会话直接视为未登录）。 */
export function getStoredSession(): ApiSession | null {
  try {
    return (
      parseStoredSession(localStorage.getItem(SESSION_KEY)) ||
      parseStoredSession(sessionStorage.getItem(SESSION_KEY))
    );
  } catch {
    return null;
  }
}

/** 持久化会话标记：rememberMe 时写 localStorage，否则只写 sessionStorage。 */
export function saveStoredSession(session: ApiSession, rememberMe = true): void {
  const raw = JSON.stringify(session);
  try {
    sessionStorage.setItem(SESSION_KEY, raw);
    if (rememberMe) localStorage.setItem(SESSION_KEY, raw);
    else localStorage.removeItem(SESSION_KEY);
  } catch {
    /* storage 不可用时退化为内存会话 */
  }
}

/** 是否记住了会话（refresh 时沿用原来的存储位置）。 */
export function isSessionRemembered(): boolean {
  try {
    return Boolean(localStorage.getItem(SESSION_KEY));
  } catch {
    return false;
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly code?: string;
  readonly payload: unknown;

  constructor(message: string, status: number, payload: unknown, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
    this.code = code;
  }
}

export interface ApiRequestInit extends Omit<RequestInit, 'body'> {
  /** 直接传对象，自动 JSON.stringify 并设置 Content-Type。 */
  json?: unknown;
  body?: BodyInit | null;
  /** 是否附加 Authorization: Bearer <wharttest.token>，默认 true。 */
  auth?: boolean;
  /** 401 时是否清 token 并回登录页，默认 true（登录接口本身可关闭）。 */
  authRedirect?: boolean;
  /** 覆盖接口前缀，默认同源相对路径。 */
  baseUrl?: string;
  /** 只读请求却用了 POST（如出网读只为沿用留痕）：不派发 WRITE_SUCCEEDED_EVENT，通知中心不必白刷一次未读数。 */
  readOnly?: boolean;
}

function extractMessage(payload: unknown, status: number): string {
  if (payload && typeof payload === 'object') {
    const body = payload as Record<string, unknown>;
    for (const key of ['message', 'detail', 'error']) {
      const value = body[key];
      if (typeof value === 'string' && value.trim()) return value;
    }
  }
  if (typeof payload === 'string' && payload.trim()) return payload;
  return `HTTP ${status}`;
}

async function readPayload(response: Response): Promise<unknown> {
  if (response.status === 204 || response.status === 205) return undefined;
  const contentType = response.headers.get('content-type') || '';
  if (contentType.includes('application/json')) {
    try {
      return await response.json();
    } catch {
      return undefined;
    }
  }
  const text = await response.text();
  return text || undefined;
}

/**
 * 统一的 fetch 封装：自动带 Bearer token、JSON 编解码、错误归一化、401 兜底。
 * 所有业务请求（页面模块与宿主壳层）都应经过这里，避免每个调用点重复处理登录态。
 */
export async function apiFetch(path: string, init: ApiRequestInit = {}): Promise<Response> {
  const {
    json,
    body,
    auth = true,
    authRedirect = true,
    baseUrl = '',
    readOnly, // 仅供 apiRequest 判断；解构出来是为了不漏进 fetch 的选项
    headers,
    credentials = 'same-origin',
    ...rest
  } = init;

  const finalHeaders = new Headers(headers);
  if (!finalHeaders.has('Accept')) finalHeaders.set('Accept', 'application/json');

  const token = getToken();
  if (auth && token && !finalHeaders.has('Authorization')) {
    finalHeaders.set('Authorization', `Bearer ${token}`);
  }

  let payloadBody = body;
  if (json !== undefined) {
    finalHeaders.set('Content-Type', 'application/json');
    payloadBody = JSON.stringify(json);
  }

  const response = await fetch(`${baseUrl}${path}`, {
    ...rest,
    body: payloadBody,
    headers: finalHeaders,
    credentials,
  });

  if (response.status === 401 && authRedirect) {
    clearSession();
    redirectToLogin();
  }

  return response;
}

/** apiFetch + JSON 解析 + 非 2xx 抛 ApiError。 */
export async function apiRequest<T = unknown>(path: string, init: ApiRequestInit = {}): Promise<T> {
  const response = await apiFetch(path, init);
  const payload = await readPayload(response);
  if (!response.ok) {
    const body: Record<string, unknown> =
      payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {};
    const code = typeof body.code === 'string' ? body.code : undefined;
    throw new ApiError(extractMessage(payload, response.status), response.status, payload, code);
  }
  const method = (init.method ?? 'GET').toUpperCase();
  if (!init.readOnly && method !== 'GET' && method !== 'HEAD' && typeof window !== 'undefined') {
    try {
      window.dispatchEvent(new CustomEvent(WRITE_SUCCEEDED_EVENT, { detail: { path } }));
    } catch {
      /* 老浏览器没有 CustomEvent 时忽略 */
    }
  }
  if (isPreferenceWrite(path, method)) notifyPreferencesChanged(path);
  return payload as T;
}

export const api = {
  fetch: apiFetch,
  request: apiRequest,
  getToken,
  clearSession,
  redirectToLogin,
};
