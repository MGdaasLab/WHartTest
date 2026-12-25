import { useEffect } from 'react';
import {
  AntdProvider,
  AppShell,
  AuthProvider,
  CompositionProvider,
  PluginBoundary,
  ThemeProvider,
  useAuth,
  useComposition,
  useTheme,
} from './host';
import { PageContractProvider } from './host/CompositionProvider';
import { PluginPage } from './host/PluginPage';
import { shellCopy, type Language } from './host/i18n';
import { LoginPage } from './pages';
import {
  DEFAULT_ROUTE,
  ROUTE_BY_ID,
  matchPluginRoute,
  matchProjectPluginRoute,
  matchStaticRoute,
  parseProjectLayerPath,
  projectPath,
  toRoutePath,
} from './routes';
import type { AppRoute } from './routes';
import { navigate, useLocationPath } from './router';
import { redirectToLogin } from './lib/api';
import { Button } from 'antd';
import { PageLoading } from './host/PageLoading';


function RouteStateGlyph({ name }: { name: 'search' | 'plugin' | 'alert' }) {
  return (
    <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      {name === 'search' ? (
        <>
          <circle cx="11" cy="11" r="6.5" />
          <path d="m16 16 4 4" />
        </>
      ) : name === 'alert' ? (
        <>
          <path d="M12 4.5 21 19.5H3z" />
          <path d="M12 10v4.5M12 17.2h.01" />
        </>
      ) : (
        <path d="M10 3h4v3a2 2 0 1 0 0 4h3v4h-3a2 2 0 1 0 0 4v3h-4v-3a2 2 0 1 0 0-4H7v-4h3a2 2 0 1 0 0-4z" />
      )}
    </svg>
  );
}

const PROJECT_COMPOSITION_ERROR_COPY: Record<
  Language,
  { title: string; retry: string }
> = {
  zh: {
    title: '项目插件配置加载失败',
    retry: '重试',
  },
  en: {
    title: 'Failed to load project plugin configuration',
    retry: 'Retry',
  },
};

/** 未命中任何路由时的 404 回落（本地静态路由 > composition 插件路由 > 404）。 */
function NotFoundPage({ path }: { path: string }) {
  const { language } = useTheme();
  const t = shellCopy(language);
  return (
    <div className="page page--fixed project-layer-state" data-not-found={path}>
      <div className="empty project-layer-state-body" role="alert">
        <span className="empty-icon" aria-hidden="true">
          <RouteStateGlyph name="search" />
        </span>
        <div className="empty-title">{t.notFoundTitle}</div>
        <div className="project-layer-actions">
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            onClick={() => navigate(DEFAULT_ROUTE.path)}
           type="primary" size="small">
            {t.backToPlatform}
          </Button>
        </div>
      </div>
    </div>
  );
}

/**
 * 模块插件已停用时，宿主页面深链的可读提示（不再把页面渲染成白屏或空壳）。
 * 插件状态以服务端 composition 为准，可在插件市场重新启用。
 */
function PluginUnavailablePage({ route }: { route: AppRoute }) {
  const { language } = useTheme();
  const { loading, refresh } = useComposition();
  const t = shellCopy(language);
  return (
    <div
      className="page page--fixed project-layer-state"
      data-plugin-disabled={route.pluginId}
      data-page={route.id}
    >
      <div className="empty project-layer-state-body" role="alert">
        <span className="empty-icon" aria-hidden="true">
          <RouteStateGlyph name="plugin" />
        </span>
        <div className="empty-title">{t.pluginDisabledTitle}</div>
        <div className="project-layer-actions">
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            onClick={() => navigate(ROUTE_BY_ID['plugin-market'].path)}
           type="primary" size="small">
            {t.openPluginMarket}
          </Button>
          <Button
            className="btn btn-sm"
            htmlType="button"
            disabled={loading}
            onClick={() => void refresh()}
           size="small">
            {t.retry}
          </Button>
          <Button
            className="btn btn-sm"
            htmlType="button"
            onClick={() => navigate(DEFAULT_ROUTE.path)}
           size="small">
            {t.backToPlatform}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** 项目层插件未在当前项目启用时的可读提示页（保留项目层壳层与项目切换器）。 */
function ProjectPluginUnavailablePage({ projectId, slug }: { projectId: string; slug: string }) {
  const { language } = useTheme();
  const t = shellCopy(language);
  return (
    <div className="page page--fixed project-layer-state" data-project-plugin-unavailable={slug}>
      <div className="empty project-layer-state-body" role="alert">
        <span className="empty-icon" aria-hidden="true">
          <RouteStateGlyph name="plugin" />
        </span>
        <div className="empty-title">{t.projectPluginUnavailableTitle}</div>
        <div className="project-layer-actions">
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            onClick={() => navigate(projectPath(projectId, 'project-overview'))}
           type="primary" size="small">
            {t.backToProjectOverview}
          </Button>
          <Button
            className="btn btn-sm"
            htmlType="button"
            onClick={() => navigate(ROUTE_BY_ID.projects.path)}
           size="small">
            {t.backToProjects}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** 项目层插件页拉取 composition 失败时的可重试错误页（复用项目层不可用页风格，不再停留在加载态）。 */
function ProjectCompositionErrorPage({
  projectId,
  slug,
  retrying,
  onRetry,
}: {
  projectId: string;
  slug: string;
  retrying: boolean;
  onRetry: () => void;
}) {
  const { language } = useTheme();
  const t = shellCopy(language);
  const errCopy = PROJECT_COMPOSITION_ERROR_COPY[language];
  return (
    <div
      className="page page--fixed project-layer-state"
      data-project-composition-error={slug}
      data-project-state="error"
    >
      <div className="empty project-layer-state-body" role="alert">
        <span className="empty-icon" aria-hidden="true">
          <RouteStateGlyph name="alert" />
        </span>
        <div className="empty-title">{errCopy.title}</div>
        <div className="project-layer-actions">
          <Button
            className="btn btn-sm btn-primary"
            htmlType="button"
            disabled={retrying}
            onClick={onRetry}
           type="primary" size="small">
            {errCopy.retry}
          </Button>
          <Button
            className="btn btn-sm"
            htmlType="button"
            onClick={() => navigate(projectPath(projectId, 'project-overview'))}
           size="small">
            {t.backToProjectOverview}
          </Button>
          <Button
            className="btn btn-sm"
            htmlType="button"
            onClick={() => navigate(ROUTE_BY_ID.projects.path)}
           size="small">
            {t.backToProjects}
          </Button>
        </div>
      </div>
    </div>
  );
}

/**
 * 路由驱动的页面容器：URL（history 深链 / 前进后退）决定渲染哪个页面。
 * 路由优先级：本地静态路由（src/routes.ts + projectRoutes.ts）> 项目层插件路由（/projects/:id/p/:slug）
 * > 平台层 composition 插件页面路由（PluginPage）> 404 回落。
 * 页面渲染时把 route.contract 通过 PageContractProvider 下发给 <PluginBoundary /> 子树，
 * 插件据此挂载 page.tab / settings.section / project.* 等扩展点。
 */
function WorkbenchRouter() {
  const { isAuthenticated, initializing } = useAuth();
  const {
    composition,
    loading,
    error: compositionError,
    syncedProjectId,
    isHostRouteEnabled,
    refresh: refreshComposition,
  } = useComposition();
  const path = useLocationPath();
  const bare = toRoutePath(path);
  const staticRoute = matchStaticRoute(path);
  const parsedProject = staticRoute ? null : parseProjectLayerPath(bare);
  const projectPluginSlug = parsedProject?.pluginSlug ?? null;
  const projectPluginProjectId = parsedProject?.projectId ?? null;
  const waitingProjectComposition = Boolean(
    projectPluginProjectId && (loading || syncedProjectId !== projectPluginProjectId),
  );
  const projectCompositionFailed = Boolean(
    waitingProjectComposition && !loading && compositionError,
  );
  const projectPluginRoute =
    projectPluginProjectId && projectPluginSlug && !waitingProjectComposition
      ? matchProjectPluginRoute(composition, projectPluginProjectId, projectPluginSlug)
      : null;
  const pluginRoute =
    staticRoute || projectPluginSlug ? null : matchPluginRoute(composition, path);

  useEffect(() => {
    if (initializing) return;
    if (isAuthenticated) {
      // /app/ 根路径与已登录访问登录页都收敛到默认页（替换历史，避免回退卡在入口）。
      if (staticRoute?.id === 'login' || bare === '/') navigate(DEFAULT_ROUTE.path, true);
      return;
    }
    // 未登录深链：保留原地址到 ?redirect=，登录后回到原页面。
    if (!staticRoute || staticRoute.id !== 'login') redirectToLogin();
  }, [initializing, isAuthenticated, staticRoute?.id, bare]);

  if (initializing) {
    return <PageLoading />;
  }

  if (!isAuthenticated || staticRoute?.id === 'login') {
    return <LoginPage />;
  }

  // 独立的 OAuth 2.1 授权确认页不套工作台侧栏与顶栏，专注完成授权确认。
  if (staticRoute?.id === 'oauth-authorize') {
    const Page = staticRoute.component;
    return <Page />;
  }

  if (staticRoute) {
    /** 带 pluginId 的宿主页面由服务端 composition 门控；插件停用时给可读提示而不是白屏。 */
    if (staticRoute.pluginId && !isHostRouteEnabled(staticRoute.path, staticRoute.pluginId)) {
      return (
        <AppShell>
          {loading ? <PageLoading /> : <PluginUnavailablePage route={staticRoute} />}
        </AppShell>
      );
    }
    const Page = staticRoute.component;
    return (
      <AppShell>
        <PageContractProvider contract={staticRoute.contract} pageId={staticRoute.id}>
          <PluginBoundary pluginId={'wharttest.page.' + staticRoute.id} slotId="page.route">
            <Page />
          </PluginBoundary>
        </PageContractProvider>
      </AppShell>
    );
  }

  if (projectPluginProjectId && projectPluginSlug) {
    return (
      <AppShell>
        {projectCompositionFailed ? (
          <ProjectCompositionErrorPage
            projectId={projectPluginProjectId}
            slug={projectPluginSlug}
            retrying={loading}
            onRetry={() => void refreshComposition(true)}
          />
        ) : waitingProjectComposition ? (
          <PageLoading />
        ) : projectPluginRoute ? (
          <PluginPage
            key={`${projectPluginProjectId}:${projectPluginRoute.page}`}
            pluginRoute={projectPluginRoute}
            projectId={projectPluginProjectId}
          />
        ) : (
          <ProjectPluginUnavailablePage
            projectId={projectPluginProjectId}
            slug={projectPluginSlug}
          />
        )}
      </AppShell>
    );
  }

  if (loading) {
    return (
      <AppShell>
        <PageLoading />
      </AppShell>
    );
  }

  if (pluginRoute) {
    return (
      <AppShell>
        <PluginPage pluginRoute={pluginRoute} />
      </AppShell>
    );
  }

  return (
    <AppShell>
      <NotFoundPage path={path} />
    </AppShell>
  );
}

export function App() {
  return (
    <AuthProvider>
      <ThemeProvider>
        <AntdProvider>
          <CompositionProvider>
            <WorkbenchRouter />
          </CompositionProvider>
        </AntdProvider>
      </ThemeProvider>
    </AuthProvider>
  );
}
