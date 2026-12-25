import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import type { CompositionResponse } from '@wharttest/ui-plugin-sdk';
import { ApiError } from '../lib/api';
import { parseProjectLayerPath } from '../projectRouteMeta';
import { holdsAny, type CapabilityPoint } from './capabilities';
import { fetchComposition } from '../registry.generated';
import { APP_BASE, toRoutePath, useLocationPath } from '../router';
import { useAuth } from './AuthProvider';

/** 服务端下发的插件页面路由（COMPOSITION-SCHEMA v1 C1 routes[]）。 */
export interface PluginRoute {
  path: string;
  page: string;
  contract: string;
}

/**
 * 宿主页面契约上下文（docs/FRONTEND-PLUGIN-CONTRACT.md 第 4 节）。
 * routes.ts 里每个宿主页面登记 contract（如 settings.users@1），
 * 页面渲染时通过本 context 下发给 <PluginBoundary /> 子树，
 * 插件据此决定在哪个契约下挂载 page.tab / settings.section 等贡献点。
 */
export interface PageContractValue {
  /** 契约名，形如 settings.users@1；插件页面为服务端下发的 page.route@1。 */
  contract: string;
  /** 宿主页面 id（routes.ts 的 route.id）或插件 page id（composition.routes[].page）。 */
  pageId?: string;
}

const PageContractContext = createContext<PageContractValue | null>(null);

export function PageContractProvider({
  contract,
  pageId,
  children,
}: PageContractValue & { children: React.ReactNode }) {
  const value = useMemo<PageContractValue>(() => ({ contract, pageId }), [contract, pageId]);
  return <PageContractContext.Provider value={value}>{children}</PageContractContext.Provider>;
}

/** 读取当前页面的契约上下文；不在页面契约内（如登录页）时返回 null。 */
export function usePageContract(): PageContractValue | null {
  return useContext(PageContractContext);
}

interface CompositionContextValue {
  composition: CompositionResponse | null;
  loading: boolean;
  /** 最近一次拉取 composition 失败时的错误信息；成功或重试开始时置为 null。 */
  error: string | null;
  /** 最近一次拉取的 composition 所对应的项目层 URL projectId（平台层为 null）。 */
  syncedProjectId: string | null;
  /** 读取服务端预计算的 uiCapabilities（展示能力，不是授权判定）。 */
  can: (uiCapabilityFlag: string) => boolean;
  /** can 的语义别名，供页面按「能力门控」术语调用。 */
  useCapability: (uiCapabilityFlag: string) => boolean;
  /** 服务端下发的插件页面路由（本地静态路由优先，未命中时才使用）。 */
  pluginRoutes: PluginRoute[];
  /**
   * 模块插件门控：pluginId 为插件市场 id（如 req-management）。
   * Composition v1 目前只发布「启用中」的贡献点（extra=forbid，不含停用清单），
   * 因此没有明确停用信息时按可用处理 —— 与静态页空存储默认全量展示保持一致；
   * 后端后续在 composition 里发布 disabledPlugins 时，此处自动收紧，无需改调用方。
   */
  isPluginAvailable: (pluginId?: string) => boolean;
  /**
   * 宿主静态路由是否由服务端 composition 确认「可用」：
   * 带 pluginId 的页面只有在 composition 的 menu / routes / nav.item 里出现同路径时才算启用；
   * 插件停用后服务端不再下发该路径，侧栏菜单与深链同步下线。
   */
  isHostRouteEnabled: (path: string, pluginId?: string) => boolean;
  refresh: (force?: boolean) => Promise<boolean>;
}

const CompositionContext = createContext<CompositionContextValue>({
  composition: null,
  loading: true,
  error: null,
  syncedProjectId: null,
  can: () => false,
  useCapability: () => false,
  pluginRoutes: [],
  isPluginAvailable: () => true,
  isHostRouteEnabled: (_path?: string, pluginId?: string) => !pluginId,
  refresh: async () => false,
});

/** 去掉 /app 基址 / query / hash / 尾斜杠，得到可比较的站内路径。 */
function normalizeRoutePath(raw: string): string {
  const clean = (raw.split('?')[0].split('#')[0] || '/').replace(/\/+$/, '') || '/';
  const bare =
    clean === APP_BASE || clean.startsWith(APP_BASE + '/')
      ? clean.slice(APP_BASE.length) || '/'
      : clean;
  return bare.startsWith('/') ? bare : '/' + bare;
}

/**
 * Host composition provider (PLUGIN-ARCHITECTURE 5.1 & CONTRACTS-v1 C1).
 * The client only renders what the server composition provides and never
 * evaluates permissions, roles, or licenses locally.
 */
export function CompositionProvider({ children }: { children: React.ReactNode }) {
  const { isAuthenticated, user, refreshSession } = useAuth();
  const locationPath = useLocationPath();
  const urlProjectId = parseProjectLayerPath(toRoutePath(locationPath))?.projectId ?? null;
  const scopeKey = isAuthenticated
    ? `${user?.id ?? ''}:${user?.role ?? ''}:${urlProjectId ?? ''}`
    : null;
  const [activeScopeKey, setActiveScopeKey] = useState<string | null>(scopeKey);
  const [composition, setComposition] = useState<CompositionResponse | null>(null);
  const [loading, setLoading] = useState<boolean>(isAuthenticated);
  const [error, setError] = useState<string | null>(null);
  const [syncedProjectId, setSyncedProjectId] = useState<string | null>(null);
  if (activeScopeKey !== scopeKey) {
    setActiveScopeKey(scopeKey);
    if (!isAuthenticated) {
      setComposition(null);
      setSyncedProjectId(null);
      setError(null);
      setLoading(false);
    } else {
      setError(null);
      setLoading(true);
    }
  }
  const etagRef = useRef<string | undefined>(undefined);
  const lastFetchedAtRef = useRef<number>(0);
  const expiresAtMsRef = useRef<number | null>(null);
  const reqSeqRef = useRef<number>(0);
  const urlProjectIdRef = useRef<string | null>(urlProjectId);
  urlProjectIdRef.current = urlProjectId;
  const compositionRef = useRef<CompositionResponse | null>(composition);
  compositionRef.current = composition;
  const syncedProjectIdRef = useRef<string | null>(syncedProjectId);
  syncedProjectIdRef.current = syncedProjectId;
  const errorRef = useRef<string | null>(error);
  errorRef.current = error;

  /**
   * 拉取 composition；插件启停、菜单位置调整、进入/切换项目层或上次拉取失败后重试时强制绕过 ETag，
   * 确保侧栏菜单、项目级插件与扩展点立即同步。
   */
  const refresh = useCallback(
    async (force = false): Promise<boolean> => {
      const ticket = ++reqSeqRef.current;
      const targetProjectId = urlProjectIdRef.current;
      if (!isAuthenticated) {
        etagRef.current = undefined;
        lastFetchedAtRef.current = 0;
        expiresAtMsRef.current = null;
        setComposition(null);
        setSyncedProjectId(null);
        setError(null);
        setLoading(false);
        return false;
      }
      const bypassEtag =
        force ||
        errorRef.current !== null ||
        syncedProjectIdRef.current !== targetProjectId ||
        compositionRef.current === null;
      if (bypassEtag) {
        setLoading(true);
      }
      setError(null);
      try {
        const res = await fetchComposition(
          bypassEtag ? undefined : etagRef.current,
          targetProjectId,
        );
        if (ticket !== reqSeqRef.current) return false;
        lastFetchedAtRef.current = Date.now();
        if (!res.notModified && res.composition) {
          etagRef.current = res.composition.etag;
          const parsedExp = Date.parse(res.composition.expiresAt);
          expiresAtMsRef.current = Number.isFinite(parsedExp) ? parsedExp : null;
          setComposition(res.composition);
        }
        setSyncedProjectId(targetProjectId);
        setError(null);
        return true;
      } catch (err) {
        if (ticket === reqSeqRef.current) {
          if (err instanceof ApiError && err.status === 401) {
            void refreshSession();
          }
          setError(
            err instanceof Error && err.message.trim()
              ? err.message.trim()
              : 'composition_load_failed',
          );
        }
        return false;
      } finally {
        if (ticket === reqSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [isAuthenticated, refreshSession],
  );

  useEffect(() => {
    if (!isAuthenticated) {
      reqSeqRef.current += 1;
      etagRef.current = undefined;
      lastFetchedAtRef.current = 0;
      expiresAtMsRef.current = null;
      setComposition(null);
      setSyncedProjectId(null);
      setError(null);
      setLoading(false);
      return undefined;
    }
    etagRef.current = undefined;
    setError(null);
    setLoading(true);
    void refresh(true);
    const onPluginChange = () => void refresh(true);
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'visible') return;
      const expired = expiresAtMsRef.current !== null && Date.now() >= expiresAtMsRef.current;
      if (expired || Date.now() - lastFetchedAtRef.current >= 5 * 60_000) {
        void refresh(false);
      }
    };
    const refreshInterval = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        void refresh(false);
      }
    }, 20 * 60_000);
    document.addEventListener('wh:pluginschange', onPluginChange);
    window.addEventListener('wh:projectchange', onPluginChange);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      reqSeqRef.current += 1;
      document.removeEventListener('wh:pluginschange', onPluginChange);
      window.removeEventListener('wh:projectchange', onPluginChange);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      window.clearInterval(refreshInterval);
    };
  }, [isAuthenticated, user?.id, user?.role, urlProjectId, refresh]);

  const can = useCallback(
    (flag: string) => Boolean(composition?.uiCapabilities?.includes(flag)),
    [composition],
  );

  /** 服务端下发的插件页面路由；停用/未授权插件的路由服务端已过滤，前端只消费。 */
  const pluginRoutes = useMemo<PluginRoute[]>(
    () =>
      (composition?.routes ?? []).map((route) => ({
        path: route.path,
        page: route.page,
        contract: route.contract,
      })),
    [composition],
  );

  const isPluginAvailable = useCallback(
    (pluginId?: string) => {
      if (!pluginId || !composition) return true;
      const disabled = (composition as unknown as { disabledPlugins?: string[] }).disabledPlugins;
      return !disabled?.includes(pluginId);
    },
    [composition],
  );

  /** composition 里实际下发（启用中）的页面路径：menu + routes + nav.item。 */
  const enabledPaths = useMemo<Set<string>>(() => {
    const paths = new Set<string>();
    if (!composition) return paths;
    for (const item of composition.menu ?? []) {
      if (item.path) paths.add(normalizeRoutePath(item.path));
    }
    for (const route of composition.routes ?? []) {
      if (route.path) paths.add(normalizeRoutePath(route.path));
    }
    for (const item of composition.slots?.['nav.item'] ?? []) {
      const data = item.data ?? {};
      const raw =
        (typeof item.path === 'string' && item.path) ||
        (typeof data.path === 'string' && data.path) ||
        '';
      if (raw) paths.add(normalizeRoutePath(raw));
    }
    return paths;
  }, [composition]);

  const isHostRouteEnabled = useCallback(
    (path: string, pluginId?: string) => {
      if (!pluginId) return true;
      if (!composition) return false;
      const disabled = (composition as unknown as { disabledPlugins?: string[] }).disabledPlugins;
      if (disabled?.includes(pluginId)) return false;
      return enabledPaths.has(normalizeRoutePath(path));
    },
    [composition, enabledPaths],
  );

  const value = useMemo<CompositionContextValue>(
    () => ({
      composition,
      loading,
      error,
      syncedProjectId,
      can,
      useCapability: can,
      pluginRoutes,
      isPluginAvailable,
      isHostRouteEnabled,
      refresh,
    }),
    [
      composition,
      loading,
      error,
      syncedProjectId,
      can,
      pluginRoutes,
      isPluginAvailable,
      isHostRouteEnabled,
      refresh,
    ],
  );

  return <CompositionContext.Provider value={value}>{children}</CompositionContext.Provider>;
}

export function useComposition() {
  return useContext(CompositionContext);
}

/**
 * 能力门控 hook（统一入口）：只读服务端 uiCapabilities，点名取自 docs/PERMISSION-ACTIONS.md §2 的操作级点。
 * 传多个能力位时「任一持有」即为真（对齐路由的 any 口径），一个都不传恒为 false（fail-closed）。
 * 页面/组件不得本地判定角色、权限或 license —— 见 CONTRACTS-v1 C1 与
 * docs/FRONTEND-PLUGIN-CONTRACT.md 的「前端只装配不判权」红线。
 */
export function useCapability(...flags: readonly CapabilityPoint[]): boolean {
  const { can } = useComposition();
  return holdsAny(can, ...flags);
}
