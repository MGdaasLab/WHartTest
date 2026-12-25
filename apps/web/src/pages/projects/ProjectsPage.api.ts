/**
 * 项目管理页的接口调用与数据钩子。
 *
 * 全部走 lib/api 的统一封装（自动带 Bearer、401 回登录、非 2xx 抛 ApiError），
 * 这里只负责 URL 拼装、响应归一化（types 模块）与页面级状态机。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError, api } from '../../lib/api';
import { useComposition } from '../../host/CompositionProvider';
import { subscribeProjectChanged } from '../../host/projectEvents';
import { cacheProjects } from '../../host/projectCache';
import { useTheme, type Language } from '../../host/ThemeProvider';
import { PROJECTS_COPY } from './ProjectsPage.i18n';
import { projectDisplayFlags, type ProjectDisplayFlags } from './ProjectsPage.caps';
import {
  normalizeDeletedProject,
  normalizeProject,
  normalizeProjectList,
  normalizeProjectMembers,
  normalizeProjectPolicyOptions,
  type DeletedProject,
  type Project,
  type ProjectCreateDraft,
  type ProjectMember,
  type ProjectMemberDraft,
  type ProjectEditDraft,
  type ProjectListPayload,
  type ProjectMembersPayload,
  type ProjectPolicy,
  type ProjectPolicyOptions,
  type ProjectStatusFilter,
} from './ProjectsPage.types';

const BASE = '/api/v1/projects';
const enc = encodeURIComponent;

/* ---------- 当前项目变化事件：实现在 host/projectEvents.ts（零依赖模块），这里原样转出给既有调用方 ---------- */

export {
  PROJECT_CHANGED_EVENT,
  notifyProjectChanged,
  subscribeProjectChanged,
  type ProjectChangedDetail,
} from '../../host/projectEvents';

/**
 * 展示门控（不做权限判断）：读 composition.uiCapabilities 里按操作级点发布的能力位，
 * 各写入口的对应关系在 ProjectsPage.caps.ts；权限仍由后端路由强校验。
 */
export function useProjectDisplayFlags(): ProjectDisplayFlags {
  const { can } = useComposition();
  return projectDisplayFlags(can);
}

/**
 * 项目成员数口径：成员接口（membersByProject）是事实来源，
 * projectsCount 字段只作为回退，避免列表页与门户卡片显示不同数字。
 */
export function resolveMemberCount(project: Project, membersByProject?: Record<string, ProjectMember[]>): number {
  const list = membersByProject?.[project.id];
  if (Array.isArray(list)) return list.length;
  return project.membersCount;
}

export interface ProjectQuery {
  status: ProjectStatusFilter;
  keyword: string;
}

export interface MemberAddDraft {
  name: string;
  systemRole: string;
}

/** 项目管理接口集合：路径与后端 app.py 中的 C3 Project API 一一对应。 */
export const projectsApi = {
  list(query: ProjectQuery): Promise<ProjectListPayload> {
    const params = new URLSearchParams();
    if (query.status !== 'all') params.set('status', query.status);
    const keyword = query.keyword.trim();
    if (keyword) params.set('keyword', keyword);
    const qs = params.toString();
    return api.request<unknown>(`${BASE}${qs ? `?${qs}` : ''}`).then(normalizeProjectList);
  },

  options(): Promise<ProjectPolicyOptions> {
    return api.request<unknown>(`${BASE}/options`).then(normalizeProjectPolicyOptions);
  },

  create(draft: ProjectCreateDraft): Promise<Project> {
    return api.request<unknown>(BASE, { method: 'POST', json: draft }).then(normalizeProject);
  },

  update(id: string, draft: ProjectEditDraft): Promise<Project> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}`, { method: 'PUT', json: draft })
      .then(normalizeProject);
  },

  updatePolicy(id: string, policy: ProjectPolicy): Promise<Project> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/policy`, { method: 'PUT', json: policy })
      .then(normalizeProject);
  },

  /** 增量 opt-in（WHTEST-752）：只改单个插件的启用开关，服务端按现值合并，不携带整份策略。 */
  updatePluginRule(id: string, pluginId: string, enabled: boolean): Promise<Project> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/policy/plugins/${enc(pluginId)}`, {
        method: 'PUT',
        json: { enabled },
      })
      .then(normalizeProject);
  },

  archive(id: string): Promise<Project> {
    return api.request<unknown>(`${BASE}/${enc(id)}/archive`, { method: 'POST' }).then(normalizeProject);
  },

  remove(id: string): Promise<DeletedProject> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}`, { method: 'DELETE' })
      .then(normalizeDeletedProject);
  },

  restore(id: string): Promise<Project> {
    return api.request<unknown>(`${BASE}/${enc(id)}/restore`, { method: 'POST' }).then(normalizeProject);
  },

  members(id: string): Promise<ProjectMembersPayload> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/members`)
      .then(normalizeProjectMembers);
  },

  replaceMembers(id: string, items: ProjectMemberDraft[]): Promise<ProjectMembersPayload> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/members`, { method: 'PUT', json: { items } })
      .then(normalizeProjectMembers);
  },

  addMember(id: string, draft: MemberAddDraft): Promise<ProjectMembersPayload> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/members`, { method: 'POST', json: draft })
      .then(normalizeProjectMembers);
  },

  removeMember(id: string, memberName: string): Promise<ProjectMembersPayload> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/members/${enc(memberName)}`, { method: 'DELETE' })
      .then(normalizeProjectMembers);
  },

  setOwner(id: string, memberName: string): Promise<ProjectMembersPayload> {
    return api
      .request<unknown>(`${BASE}/${enc(id)}/members/${enc(memberName)}/owner`, { method: 'PUT' })
      .then(normalizeProjectMembers);
  },
};

/** 把接口异常翻译为双语可读文案，403 单独给出权限提示。 */
export function describeError(error: unknown, language: Language = 'zh'): string {
  const copy = PROJECTS_COPY[language].errors;
  if (error instanceof ApiError) {
    // 服务端拒绝保留字（项目标识不能与 /api/v1/projects/ 下的静态路径段重名）：按错误码映射成双语提示，
    // 不回显服务端的中文文案（英文模式下会中英混杂）。
    if (error.code === 'reserved_project_key') return copy.reservedProjectKey;
    if (error.status === 403) {
      const detail = error.message && error.message !== 'HTTP 403' ? error.message : undefined;
      return copy.forbidden(detail);
    }
    if (error.code === 'outbound_target_invalid') return copy.outboundTargetInvalid;
    // 成员保存被服务端拒绝时同样映射成双语，不回显服务端的中文文案（英文界面会中英混杂）。
    if (error.code === 'member_user_not_found') return copy.memberUserNotFound;
    if (error.code === 'member_user_disabled') return copy.memberUserDisabled;
    // WHTEST-1478：保存时项目已不在服务端（重启 / 快照回放丢失或被他人删除）——给双语可读
    // 提示而不是回显服务端英文原文；调用方（ProjectsPage）会同时刷新列表去掉过期行。
    if (error.code === 'project_not_found') return copy.projectMissing;
    if (error.status === 401) return copy.unauthorized;
    if (error.status === 404) return error.message || copy.notFound;
    if (error.status >= 500) return copy.server(error.status);
    return error.message || copy.requestFailed(error.status);
  }
  if (error instanceof Error && error.message) return error.message;
  return copy.network;
}

export function useProjectPolicyOptions(enabled = true) {
  const { language } = useTheme();
  const [data, setData] = useState<ProjectPolicyOptions | null>(null);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string | null>(null);
  const ticketRef = useRef(0);

  const load = useCallback(async () => {
    if (!enabled) {
      setLoading(false);
      setError(null);
      return;
    }
    const ticket = ++ticketRef.current;
    setLoading(true);
    setError(null);
    try {
      const payload = await projectsApi.options();
      if (ticket === ticketRef.current) setData(payload);
    } catch (err) {
      if (ticket === ticketRef.current) setError(describeError(err, language));
    } finally {
      if (ticket === ticketRef.current) setLoading(false);
    }
  }, [enabled, language]);

  useEffect(() => {
    if (enabled) {
      void load();
    } else {
      setLoading(false);
    }
  }, [enabled, load]);

  return { data, loading, error, reload: load };
}

/** 输入防抖：搜索框每次按键都请求会抖动，收口到一个值再触发列表刷新。 */
export function useDebouncedValue<T>(value: T, delay = 280): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(value), delay);
    return () => window.clearTimeout(timer);
  }, [value, delay]);
  return debounced;
}

export interface ProjectsListState {
  data: ProjectListPayload | null;
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
}

export function useProjectsList(status: ProjectStatusFilter, keyword: string): ProjectsListState {
  const { language } = useTheme();
  const [data, setData] = useState<ProjectListPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const ticketRef = useRef(0);

  const load = useCallback(async () => {
    const ticket = ++ticketRef.current;
    setLoading(true);
    setError(null);
    try {
      const payload = await projectsApi.list({ status, keyword });
      if (ticket === ticketRef.current) {
        setData(payload);
        // 列表里归一化出的项目写入项目层缓存：「进入」时直接就绪，项目详情由壳层后台重校验。
        cacheProjects(payload.items);
      }
    } catch (err) {
      if (ticket === ticketRef.current) setError(describeError(err, language));
    } finally {
      if (ticket === ticketRef.current) setLoading(false);
    }
  }, [status, keyword, language]);

  useEffect(() => {
    void load();
  }, [load]);

  // 卸载（含换账号时整个子树重挂）后晚到的列表响应作废：不再 setData，也不再把上一个账号看到的项目写进项目缓存。
  useEffect(
    () => () => {
      ticketRef.current += 1;
    },
    [],
  );

  // 当前项目变化（顶栏切换 / 进入 / 删除当前项目）后重新拉取：让「当前」标记与项目数据跟着当前项目走。
  useEffect(() => subscribeProjectChanged(() => void load()), [load]);

  return { data, loading, error, reload: load };
}
