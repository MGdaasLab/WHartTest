import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import {
  ApiError,
  apiRequest,
  clearSession,
  getStoredSession,
  isSessionRemembered,
  saveStoredSession,
} from '../lib/api';
import type { ApiSession } from '../lib/api';
import { chatStreamStore } from '../pages/chat/ChatStreamStore';
import { clearAccountScopedState } from './accountScope';
import { clearProjectCache } from './projectCache';

export interface AuthUser {
  id: string;
  email: string;
  name: string;
  role: string;
  /** 角色展示名（角色名）；role 是角色 id，资料弹窗等展示位用 roleName（WHTEST-985）。 */
  roleName: string;
  avatarUrl?: string | null;
  avatarSeed?: string;
  /** 系统初始化账号（内置初始管理员）标记：引导弹窗等初始化体验只对它开放。 */
  isInitialAccount: boolean;
}

export interface LoginResult {
  mfaRequired: boolean;
}

interface AuthContextValue {
  /** 当前会话标记；真正的会话凭据是后端下发的 HttpOnly cookie。 */
  session: ApiSession | null;
  user: AuthUser | null;
  isAuthenticated: boolean;
  /** 首次通过 HttpOnly cookie 恢复会话中；为 true 时路由层不应跳登录页。 */
  initializing: boolean;
  login: (email: string, password: string, rememberMe?: boolean) => Promise<LoginResult>;
  /**
   * SSO 登录建会话；登录不再要求 MFA 码（WHTEST-2155）。服务端未返回会话时这里抛错且绝不写会话
   * （契约里的 mfaRequired 兜底同样 fail-closed）。
   */
  ssoLogin: (provider: string) => Promise<void>;
  logout: () => Promise<void>;
  /** 会话恢复：以 HttpOnly cookie 为准拉 /auth/me 刷新用户与角色信息。 */
  refreshSession: () => Promise<void>;
}

interface LoginResponse {
  ok: boolean;
  mfaRequired?: boolean;
  session?: ApiSession | null;
  redirectTo?: string;
}

const AuthContext = createContext<AuthContextValue | null>(null);

function toAuthUser(session: ApiSession): AuthUser {
  return {
    id: session.userId,
    email: session.email,
    name: session.displayName,
    role: session.role,
    roleName: session.roleName || '',
    avatarUrl: session.avatarUrl ?? null,
    avatarSeed: session.avatarSeed || '',
    isInitialAccount: session.isInitialAccount === true,
  };
}

/**
 * 登录账号变化时清掉账号级状态：对话流、项目快照缓存（里面是上一个账号可见的项目快照），以及各模块经
 * accountScope 登记的模块级状态（如当前项目同步的认知）。登出、会话失效、/auth/me 返回的是另一个账号、登录写入另一个账号的会话
 * 四处都走它；再由 AppShell 按账号 id 重新挂载项目层门控，页面状态整体重来。
 * 这里只能依赖零依赖模块（accountScope / projectCache）：持有这些状态的模块，导入链会绕回 AuthProvider。
 */
function resetAccountScopedState(): void {
  chatStreamStore.resetAll();
  clearProjectCache();
  clearAccountScopedState();
}

/**
 * 登录态以「HttpOnly cookie + 后端 SessionInfo」为准：
 * - 后端 POST /api/v1/auth/login 只返回 session.sessionId 并下发 wharttest_session cookie（没有 token）；
 * - 客户端把该 SessionInfo 作为会话标记持久化（sessionStorage / rememberMe 时 localStorage），
 *   刷新后用 /api/v1/auth/me 恢复用户信息，实际鉴权由 cookie 随请求同源携带；
 * - 不再伪造 Bearer token；lib/api.ts 仅在存在历史 token（API Key 场景）时才附加 Authorization。
 */
export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [session, setSession] = useState<ApiSession | null>(() => getStoredSession());
  // 本地没有会话标记时仍可能持有 HttpOnly cookie（如外部 MCP 客户端新开标签页授权）：
  // 先等待 /auth/me 判定，避免在恢复完成前误跳登录页。
  const [initializing, setInitializing] = useState(() => !getStoredSession());
  const [user, setUser] = useState<AuthUser | null>(() => {
    const stored = getStoredSession();
    return stored ? toAuthUser(stored) : null;
  });
  /**
   * 内存里的当前会话：账号级状态（对话流、项目缓存、当前项目认知）属于它的账号。写会话的回调都是空依赖的 useCallback，
   * 读不到 state，经这个 ref 读。
   */
  const sessionRef = useRef<ApiSession | null>(session);
  sessionRef.current = session;

  const persistSession = useCallback((next: ApiSession, rememberMe: boolean) => {
    // 登录路径与 refreshSession 的判定对称：本地已有的会话标记与新会话不是同一个账号，或标记已缺失（refreshSession 的
    // 「本地会话标记缺失」分支不清状态，之后换账号登录就只剩这里能清）→ 先清上一个账号的状态，再写入新会话。
    // 读的是存储里的最新标记而不是闭包里的 state：本函数保持空依赖，不会有过期闭包。
    // 这里拿标记当基准就够：登录表单只在未登录时出现（App.tsx 把已登录访问登录页收敛到默认页），内存里没有当前会话可比。
    const stored = getStoredSession();
    if (!stored || stored.userId !== next.userId || stored.tenantId !== next.tenantId) resetAccountScopedState();
    setSession(next);
    setUser(toAuthUser(next));
    saveStoredSession(next, rememberMe);
  }, []);

  const refreshSession = useCallback(async () => {
    const stored = getStoredSession();
    try {
      const me = await apiRequest<ApiSession>('/api/v1/auth/me', {
        auth: false,
        authRedirect: false,
      });
      const sessionId = stored?.sessionId || me.sessionId || '';
      if (!sessionId) {
        setSession(null);
        setUser(null);
        return;
      }
      const next: ApiSession = { ...(stored ?? {}), ...me, sessionId };
      // /auth/me 返回的可能是另一个账号（另一个窗口登出后换了账号登录，本页还活着）：
      // 先清上一个账号的状态，再写入新会话——否则新账号会先看到上一个账号的项目名与「当前项目」认知。
      // 基准是内存里的会话（账号级状态属于它的账号），内存里没有会话时才是存储里的标记。只比标记不够：
      // 那个窗口勾着「记住我」时，两边共享的 localStorage 标记已经被它换成新账号，本页内存里还是旧账号。
      const owner = sessionRef.current ?? stored;
      if (owner && (next.userId !== owner.userId || next.tenantId !== owner.tenantId)) {
        resetAccountScopedState();
      }
      setSession(next);
      setUser(toAuthUser(next));
      saveStoredSession(next, stored ? isSessionRemembered() : false);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        resetAccountScopedState();
        clearSession();
        setSession(null);
        setUser(null);
      } else if (!stored) {
        setSession(null);
        setUser(null);
      }
      // 网络或临时不可用时保留本地会话，避免刷新误踢出。
    } finally {
      setInitializing(false);
    }
  }, []);

  useEffect(() => {
    // 本地没有会话标记也必须尝试 /auth/me：HttpOnly cookie 可能仍然有效（新标签页 / OAuth 授权页）。
    void refreshSession();
  }, [refreshSession]);

  const login = useCallback(
    async (email: string, password: string, rememberMe = true): Promise<LoginResult> => {
      const data = await apiRequest<LoginResponse>('/api/v1/auth/login', {
        method: 'POST',
        json: {
          email,
          password,
          remember_me: rememberMe,
        },
        auth: false,
        authRedirect: false,
      });

      if (data.mfaRequired || !data.session) {
        // 契约兜底：登录已不要求 MFA，服务端仍回「需要动态码」/ 无会话时 fail-closed，绝不写会话。
        throw new ApiError(
          '该账号已启用二次验证，请先完成 MFA 验证后再登录',
          401,
          data,
          'mfa_required',
        );
      }

      persistSession(data.session, rememberMe);
      return { mfaRequired: false };
    },
    [persistSession],
  );

  const ssoLogin = useCallback(
    async (provider: string): Promise<void> => {
      const data = await apiRequest<LoginResponse>(
        `/api/v1/auth/sso/${encodeURIComponent(provider)}/login`,
        {
          method: 'POST',
          auth: false,
          authRedirect: false,
        },
      );
      if (!data.session) {
        if (data.mfaRequired) {
          // 契约兜底：登录已不要求 MFA（WHTEST-2155），服务端仍回「需要动态码」时 fail-closed，绝不写会话。
          throw new ApiError(
            '该账号已启用二次验证，请先完成 MFA 验证后再登录',
            401,
            data,
            'mfa_required',
          );
        }
        throw new ApiError('SSO 登录未返回会话', 401, data, 'sso_no_session');
      }
      persistSession(data.session, true);
    },
    [persistSession],
  );

  const logout = useCallback(async () => {
    // SPA 登出不刷新页面：对话流、项目缓存与已登记的模块级状态都是上一个登录账号的，必须一并清空，
    // 否则下一个账号经后退键落到项目深链会先渲染出对方可见的项目名。
    resetAccountScopedState();
    // 服务端清 cookie（Set-Cookie: Max-Age=0），本地清会话标记与用户信息。
    await apiRequest('/api/v1/auth/logout', { method: 'POST', authRedirect: false }).catch(() => null);
    setSession(null);
    setUser(null);
    clearSession();
  }, []);

  return (
    <AuthContext.Provider
      value={{
        session,
        user,
        isAuthenticated: Boolean(session?.sessionId && user),
        initializing,
        login,
        ssoLogin,
        logout,
        refreshSession,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within AuthProvider');
  }
  return ctx;
}
