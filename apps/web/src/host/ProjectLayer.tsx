import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, apiRequest } from '../lib/api';
import { normalizeProject, type Project } from '../pages/projects/ProjectsPage.types';
import { parseProjectLayerPath, PROJECTS_PATH } from '../projectRoutes';
import { currentPath, navigate, toRoutePath, useLocationPath } from '../router';
import {
  onProjectAlign,
  resetCurrentProjectSync,
  scheduleCurrentProjectRecheck,
  syncCurrentProject,
} from './currentProjectSync';
import { shellCopy, type ShellCopy } from './i18n';
import { cacheProjects, dropCachedProject, getCachedProject, projectCacheGeneration } from './projectCache';
import {
  ProjectLayerContext,
  useProjectLayer,
  type ProjectLayerStatus,
  type ProjectLayerValue,
} from './projectLayerContext';
import { useTheme } from './ThemeProvider';
import { Button } from 'antd';


/**
 * 项目层门控的状态机与不可用页。上下文本身（类型、createContext、useProjectLayer）在零依赖的
 * projectLayerContext.ts：页面模块从那里取，不 import 本模块（本模块依赖路由表 projectRoutes.ts，
 * 路由表登记着页面组件，循环依赖）；这里原样转出，既有调用方（AppShell / ProjectSwitcher）不必改。
 * 当前项目由壳层从 URL 解析一次后放进上下文，页面只用 useProjectLayer() 读取，不要再自己读地址栏。
 * 前端不判成员 / 角色：项目是否存在、是否归档、当前用户能否访问，全部以服务端 GET /api/v1/projects/{id} 的结果为准。
 * 顶栏的项目切换器在 ProjectSwitcher.tsx。项目快照缓存的函数只在 projectCache.ts（零依赖模块），这里不转出。
 */
export { useProjectLayer };
export type { ProjectLayerStatus, ProjectLayerValue };

/* ---------- 状态机 ---------- */

interface ProjectLayerState {
  projectId: string | null;
  status: ProjectLayerStatus;
  project: Project | null;
}

const NO_PROJECT: ProjectLayerState = { projectId: null, status: 'ready', project: null };

function initialState(projectId: string | null): ProjectLayerState {
  if (!projectId) return NO_PROJECT;
  const cached = getCachedProject(projectId);
  if (!cached) return { projectId, status: 'loading', project: null };
  return {
    projectId,
    status: cached.status === 'archived' ? 'archived' : 'ready',
    project: cached,
  };
}

/** 站内地址（带 /app 基址与查询串）当前落在的项目 id（含项目层插件路由）；不在项目层时为 null。 */
const projectOfRoute = (location: string): string | null =>
  parseProjectLayerPath(toRoutePath(location))?.projectId ?? null;

export function useProjectLayerState(projectId: string | null, userId: string | null): ProjectLayerValue {
  const path = useLocationPath();
  const [state, setState] = useState<ProjectLayerState>(() => initialState(projectId));
  // 派生 state 重置：项目变化时在 render 期间同步回到该项目的初始态（命中缓存直接 ready），当帧生效。
  if (state.projectId !== projectId) setState(initialState(projectId));
  const ticketRef = useRef(0);
  /**
   * 地址仍落在 projectId 上时才重校验。历史导航（popstate）时本钩子订阅的路径会先于壳层解析出的
   * projectId 更新一次渲染，离开 / 进入项目层的那一帧两者不一致：那一帧不能拿旧 projectId 去重校验，
   * 更不能据此同步服务端的当前项目。
   */
  const routePath = projectId !== null && projectOfRoute(path) === projectId ? path : null;

  const load = useCallback(async () => {
    if (!projectId) return;
    const ticket = ++ticketRef.current;
    // 发请求之前记下项目缓存的代数：换账号时缓存先清空、门控隔一拍才按账号 id 重挂（卸载时的作废要等到那时），
    // 这一拍里落定的详情响应是旧账号会话下处理出来的，不能写回刚清空的缓存。
    const generation = projectCacheGeneration();
    // 请求期间被更新的重校验取代、人已经离开该项目（回平台层 / 切到别的项目），或项目缓存被整体清空过（换账号）：这次结果作废。
    const stale = () =>
      ticket !== ticketRef.current ||
      projectOfRoute(currentPath()) !== projectId ||
      generation !== projectCacheGeneration();
    try {
      const raw = await apiRequest<unknown>(`/api/v1/projects/${encodeURIComponent(projectId)}`);
      if (stale()) return;
      const project = normalizeProject(raw);
      // 兜底：详情返回的不是请求的那个项目（服务端把标识与 /api/v1/projects/ 下静态路径段重名的项目的详情请求
      // 交给了静态接口，如 overview / options）→ 一律按不存在处理，不把别的数据当成项目渲染出来。
      if (project.id !== projectId) {
        dropCachedProject(projectId);
        setState((current) => (current.projectId === projectId ? { projectId, status: 'not_found', project: null } : current));
        return;
      }
      cacheProjects([project]);
      setState((current) =>
        current.projectId === projectId
          ? { projectId, status: project.status === 'archived' ? 'archived' : 'ready', project }
          : current,
      );
      // 服务端的「当前项目」跟着人正在看的项目走（快捷对话、新会话按它归属）；这个请求轮到自己时页面还得显示着它。
      // 已归档项目不同步：服务端拒绝（400 project_archived），门控照常渲染它的详情（写操作由服务端拒绝）。
      if (project.status !== 'archived') void syncCurrentProject(project, () => !stale());
    } catch (err) {
      if (stale()) return;
      // 跨租户 / 不可见 / 已删除一律是 404 project_not_found（服务端不区分，前端也不猜）。
      const notFound = err instanceof ApiError && err.status === 404;
      // 403 是没有 project.view（permission_denied / role_missing）：不是加载失败，重试没有意义，单独成态。
      const forbidden = err instanceof ApiError && err.status === 403;
      if (notFound || forbidden) dropCachedProject(projectId);
      setState((current) => {
        if (current.projectId !== projectId) return current;
        if (notFound) return { projectId, status: 'not_found', project: null };
        if (forbidden) return { projectId, status: 'forbidden', project: null };
        // 已有可用项目时后台重校验失败（网络 / 5xx）不打断使用，错误由页面自己的请求反馈。
        if (current.status === 'ready' || current.status === 'archived') return current;
        return { projectId, status: 'error', project: null };
      });
    }
  }, [projectId]);

  // 挂载与项目层内每次路由变化都后台重校验：项目被归档 / 删除 / 移出成员后自动切到不可用页。
  useEffect(() => {
    if (routePath) void load();
  }, [load, routePath]);

  // 壳层卸载（登出不经过平台层；换账号时按账号 id 重新挂载）时整体重置同步模块；回平台层不清——认知是关于服务端的，
  // 再次进入同一项目不必重发。同时让在途的详情请求作废：它带的是上一个账号的会话，晚到的结果不能再写进缓存、也不能再触发同步。
  useEffect(
    () => () => {
      ticketRef.current += 1;
      resetCurrentProjectSync();
    },
    [],
  );

  // 当前项目需要对齐时（显式切换以放弃 / 失败结局结束、回到标签页核对之后）为当前项目补一次视图同步。
  // 只在项目就绪且未归档期间订阅：只有服务端确认可用的项目才会被同步，已归档 / 无权访问的不会被误发；
  // 回调执行时订阅仍有效且路由仍显示该项目才发（同步模块自己不读路由）。
  useEffect(() => {
    const current = state.project;
    if (state.status !== 'ready' || !current) return;
    let subscribed = true;
    const stillShown = () => subscribed && projectOfRoute(currentPath()) === current.id;
    const unsubscribe = onProjectAlign(() => void syncCurrentProject(current, stillShown));
    return () => {
      subscribed = false;
      unsubscribe();
    };
  }, [state.status, state.project]);

  // 回到标签页（visibilitychange → visible / window focus）核对一次服务端当前项目。挂在壳层整个生命周期上：
  // 人在平台层时别的标签页 / 设备改了它，回到本标签页同样要刷新认知，否则随后进入项目层会按旧认知跳过同步。
  useEffect(() => {
    const onReturn = () => {
      if (document.visibilityState === 'visible') scheduleCurrentProjectRecheck();
    };
    document.addEventListener('visibilitychange', onReturn);
    window.addEventListener('focus', onReturn);
    return () => {
      document.removeEventListener('visibilitychange', onReturn);
      window.removeEventListener('focus', onReturn);
    };
  }, []);

  const retry = useCallback(() => {
    setState((current) =>
      current.projectId === projectId ? { projectId, status: 'loading', project: null } : current,
    );
    void load();
  }, [projectId, load]);

  const { status, project } = state;
  return useMemo(
    () => ({ projectId, project, status, retry, userId }),
    [projectId, project, status, retry, userId],
  );
}

/* ---------- Context ---------- */

export function ProjectLayerProvider({
  projectId,
  userId,
  children,
}: {
  projectId: string | null;
  /** 登录账号 id（壳层从会话取）；Provider 以它为 key，账号变了整层重挂。 */
  userId: string | null;
  children: React.ReactNode;
}) {
  const value = useProjectLayerState(projectId, userId);
  return <ProjectLayerContext.Provider value={value}>{children}</ProjectLayerContext.Provider>;
}

/* ---------- 门控：内容区按项目状态决定渲染页面 / 骨架 / 不可用页 ---------- */

function StateGlyph({ name }: { name: 'search' | 'lock' | 'alert' }) {
  return (
    <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      {name === 'search' ? (
        <>
          <circle cx="11" cy="11" r="6.5" />
          <path d="m16 16 4 4" />
        </>
      ) : name === 'lock' ? (
        <>
          <rect x="5" y="10.5" width="14" height="9.5" rx="2" />
          <path d="M8 10.5V7.5a4 4 0 0 1 8 0v3" />
        </>
      ) : (
        <>
          <path d="M12 4.5 21 19.5H3z" />
          <path d="M12 10v4.5M12 17.2h.01" />
        </>
      )}
    </svg>
  );
}

function ProjectLayerSkeleton() {
  const { language } = useTheme();
  return (
    <div className="page page--fixed project-layer-state" role="status" aria-label={shellCopy(language).projectLoading}>
      <div className="empty project-layer-state-body" aria-hidden="true">
        <div className="project-layer-skeleton">
          <span className="skeleton project-layer-skeleton-title" />
          <span className="skeleton project-layer-skeleton-line" />
          <span className="skeleton project-layer-skeleton-line project-layer-skeleton-line--short" />
        </div>
      </div>
    </div>
  );
}

/** 已归档不是不可用态：门控照常渲染它的详情（WHTEST-758），写操作由服务端拒绝（400 project_archived）。 */
type UnavailableStatus = Exclude<ProjectLayerStatus, 'ready' | 'loading' | 'archived'>;

const UNAVAILABLE_COPY = {
  not_found: 'projectNotFound',
  forbidden: 'projectForbidden',
  error: 'projectLoadFailed',
} as const satisfies Record<UnavailableStatus, keyof ShellCopy>;
const UNAVAILABLE_GLYPH = {
  not_found: 'search',
  forbidden: 'lock',
  error: 'alert',
} as const satisfies Record<UnavailableStatus, 'search' | 'lock' | 'alert'>;

/**
 * 不可用页：文案与图标按状态取；「返回项目管理」恒有，「重新加载」只有 error（加载失败）才给——
 * 不存在 / 无权访问不是重试能解决的。
 */
function ProjectUnavailablePage({ status, onRetry }: { status: UnavailableStatus; onRetry: () => void }) {
  const { language } = useTheme();
  const t = shellCopy(language);
  return (
    <div
      className="page page--fixed project-layer-state"
      data-page="project-unavailable"
      data-project-state={status}
    >
      <div className="empty project-layer-state-body" role="alert">
        <span className="empty-icon" aria-hidden="true">
          <StateGlyph name={UNAVAILABLE_GLYPH[status]} />
        </span>
        <div className="empty-title">{t[UNAVAILABLE_COPY[status]]}</div>
        <div className="project-layer-actions">
          <Button className="btn btn-sm" htmlType="button" onClick={() => navigate(PROJECTS_PATH)} size="small">
            {t.backToProjects}
          </Button>
          {status === 'error' ? (
            <Button className="btn btn-sm btn-primary" htmlType="button" onClick={onRetry} type="primary" size="small">
              {t.retry}
            </Button>
          ) : null}
        </div>
      </div>
    </div>
  );
}

/**
 * 放在内容区包住页面：加载中显示骨架，项目不存在 / 无权访问 / 加载失败显示不可用页，
 * 其余（含平台层与已归档项目——详情照常渲染，写操作由服务端拒绝）原样渲染 children——页面组件在就绪前不会挂载，也就不会发出注定失败的请求。
 */
export function ProjectGate({ children }: { children: React.ReactNode }) {
  const { projectId, status, retry } = useProjectLayer();
  if (projectId && status !== 'ready' && status !== 'archived') {
    return status === 'loading' ? (
      <ProjectLayerSkeleton />
    ) : (
      <ProjectUnavailablePage status={status} onRetry={retry} />
    );
  }
  return <>{children}</>;
}
