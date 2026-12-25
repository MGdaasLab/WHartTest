/**
 * 项目管理页（/app/projects）：真实接口驱动，覆盖项目列表、侧边栏新建/编辑、归档/恢复、
 * 进入项目层（设为当前项目后落到项目概览）、成员与项目级工具/插件/大模型策略配置。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Slot, ToastHost, useToasts, type ToastTone } from '../../host';
import { useAuth } from '../../host/AuthProvider';
import { ONBOARDING_PROJECT_CREATED_EVENT } from '../../host/onboarding/onboarding';
import { cacheProjects, dropCachedProject } from '../../host/projectCache';
import { noteServerCurrentProject, switchProject } from '../../host/currentProjectSync';
import { useTheme } from '../../host/ThemeProvider';
import { ApiError, apiRequest } from '../../lib/api';
import { currentPath, navigate } from '../../router';
import { projectPath } from '../../projectRouteMeta';
import {
  describeError,
  notifyProjectChanged,
  projectsApi,
  useDebouncedValue,
  useProjectDisplayFlags,
  useProjectsList,
} from './ProjectsPage.api';
import { ProjectDialog } from './ProjectsPage.drawer';
import { PROJECTS_COPY } from './ProjectsPage.i18n';
import { ProjectsList } from './ProjectsPage.list';
import { ProjectsTable, ProjectsToolbar } from './ProjectsPage.parts';
import {
  createProjectViewSync,
  readProjectViewMode,
  writeProjectViewMode,
  type ProjectViewMode,
} from './ProjectsPage.viewPreference';
import {
  ConfirmDialog,
  ProjectsEmpty,
  ProjectsError,
  ProjectsSkeleton,
  type ConfirmSpec,
} from './ProjectsPage.states';
import { AppPagination, DEFAULT_PAGE_SIZE } from '../../components';
import {
  DEFAULT_PROJECT_SORT,
  PROJECT_CARD_PAGE_SIZE,
  PROJECT_CARD_PAGE_SIZE_OPTIONS,
  paginateProjects,
  readProjectSort,
  sortProjects,
  writeProjectSort,
  type ProjectSort,
} from './ProjectsPage.listing';
import {
  type Project,
  type ProjectCreateDraft,
  type ProjectDialogTab,
  type ProjectEditDraft,
  type ProjectMemberDraft,
  type ProjectPolicy,
  type ProjectStatusFilter,
} from './ProjectsPage.types';
import './ProjectsPage.css';
import { Button } from 'antd';
import { FolderPlus, RefreshCcw } from 'lucide-react';


/** 「卡片 / 列表」视图偏好的按账号服务端同步实例：页面传 apiRequest，读写都走 /api/v1/me/ui-prefs/projects-view-mode。 */
const projectViewSync = createProjectViewSync(apiRequest);

type DialogState =
  | { mode: 'create'; initialTab: ProjectDialogTab }
  | { mode: 'edit'; project: Project; initialTab: ProjectDialogTab }
  | null;

export function ProjectsPage() {
  const [status, setStatus] = useState<ProjectStatusFilter>('all');
  const [keyword, setKeyword] = useState('');
  const debouncedKeyword = useDebouncedValue(keyword.trim(), 280);
  const { data, loading, error, reload } = useProjectsList(status, debouncedKeyword);
  const { items: toasts, push, dismiss } = useToasts();
  // 写入口各按操作级点显隐（ProjectsPage.caps.ts）：新建 / 编辑 / 归档 / 删除互不隐含。
  const { canCreate, canEdit, canArchive, canDelete, canManageMembers, canManagePolicy } =
    useProjectDisplayFlags();
  const { user } = useAuth();
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];

  // 视图偏好按账号存服务端（ProjectsPage.viewPreference + /api/v1/me/ui-prefs/projects-view-mode）：localStorage
  // 仍是首帧同步读的缓存，服务端读不到 / 请求失败一律静默回落本地缓存；默认卡片流。
  const [view, setView] = useState<ProjectViewMode>(() => readProjectViewMode(user?.id));
  // 账号 id 变化（换账号重挂）后按新账号重读本地缓存：缓存键带账号 id，不能沿用上一个账号的记录。
  useEffect(() => {
    setView(readProjectViewMode(user?.id));
  }, [user?.id]);
  // 服务端读回（口径同 host/navOrderSync）：绑定账号 GET 一次——有值覆盖本地缓存并经回调重读，
  // 没值把本地值首次迁移上去；服务端值落地发生在本地写之后时按序号守卫丢弃，不打扰交互。
  useEffect(
    () => projectViewSync.bind(user?.id ?? null, () => setView(readProjectViewMode(user?.id))),
    [user?.id],
  );
  const changeView = useCallback(
    (next: ProjectViewMode) => {
      setView(next);
      writeProjectViewMode(user?.id, next);
      // 本地写落定即推服务端（keepalive）；失败静默，本地缓存不受影响。
      projectViewSync.noteLocalWrite(user?.id ?? null);
    },
    [user?.id],
  );

  const [dialog, setDialog] = useState<DialogState>(null);
  const [confirm, setConfirm] = useState<ConfirmSpec | null>(null);
  const [actingId, setActingId] = useState<string | null>(null);

  const notify = useCallback(
    (message: string, tone: ToastTone = 'success') => push(message, tone),
    [push],
  );

  const projects = data?.items ?? [];
  const currentProjectId = data?.currentProjectId ?? '';
  const filtered = status !== 'all' || debouncedKeyword.length > 0;

  // 排序与前端分页（ProjectsPage.listing 纯函数，卡片 / 列表两视图共用同一份状态）：
  // 默认复合排序（t-1319）：状态优先（进行中在前、已归档垫底）+ 创建时间倒序
  // （created_at 已补进数据链路：契约 Project.createdAt，存量回填 updated_at）；
  // 筛选 / 搜索 / 排序变化都把页码拨回第 1 页。
  // 排序偏好按用户记本地（ProjectsPage.listing 的 readProjectSort，键带账号 id）：首帧同步读，
  // 损坏 / 白名单外回落默认；顶栏项目选择器读同一份偏好，下拉顺序跟随列表排序。
  const [sort, setSort] = useState<ProjectSort>(() => readProjectSort(user?.id));
  // 账号 id 变化（换账号重挂）后按新账号重读排序偏好，不沿用上一个账号的记录。
  useEffect(() => {
    setSort(readProjectSort(user?.id));
  }, [user?.id]);
  const [page, setPage] = useState(1);
  // 两视图共用同一份页码，但页大小按视图分开：卡片流的卡片更高，单独用 9 / 15 / 30 / 60 / 90；
  // 列表视图继续用全局分页默认（20）与全局选项。
  const [listPageSize, setListPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [cardPageSize, setCardPageSize] = useState(PROJECT_CARD_PAGE_SIZE);
  const isListView = view === 'list';
  const activePageSize = isListView ? listPageSize : cardPageSize;
  const changeStatus = useCallback((next: ProjectStatusFilter) => {
    setStatus(next);
    setPage(1);
  }, []);
  const changeKeyword = useCallback((next: string) => {
    setKeyword(next);
    setPage(1);
  }, []);
  const changeSort = useCallback((next: ProjectSort) => {
    setSort(next);
    setPage(1);
    // 排序偏好按用户写本地：顶栏项目选择器（ProjectSwitcher）读同一份，下拉顺序跟随。
    writeProjectSort(user?.id, next);
  }, [user?.id]);
  // 全量先排序再切页：卡片流与列表拿的是同一份切片，统计条（summary）数字不参与分页。
  const sorted = sortProjects(projects, sort);
  const projectPage = paginateProjects(sorted, page, activePageSize);

  // 每次拿到列表就把列表里的服务端当前项目记入同步模块的认知：「进入」等待期间人导航走了，模块回滚到的出发项目就是它。
  // 列表可能比认知旧（别的标签页切走后本标签页回到前台核对过），认知也可能比列表旧（归档当前项目后列表重拉过），
  // 以最近一次拿到的为准。放在 effect 里：卸载后晚到的列表响应不再触发渲染，也就不会写认知。
  useEffect(() => {
    noteServerCurrentProject(data?.currentProjectId ?? '');
  }, [data]);

  /** 一次「进入」在途：期间再点别的行不重复进入、也不动 actingId——否则前一行的按钮会在它的请求落定前被重新启用。用 ref 而不是 state——同一帧内的连点都读得到。 */
  const enteringRef = useRef(false);

  /** 经唯一入口的显式切换设为当前项目（维持列表的「当前」标记）后进入项目层，落点是项目概览；失败留在列表页并提示。
   *  已归档项目例外（WHTEST-758）：服务端拒绝 select（400 project_archived），直接落概览——门控照常渲染详情，写操作由服务端拒绝，服务端当前项目指针不变。 */
  const enterProject = async (project: Project) => {
    if (enteringRef.current) return;
    enteringRef.current = true;
    setActingId(project.id);
    const fromPath = currentPath();
    try {
      if (project.status === 'archived') {
        cacheProjects([project]);
        navigate(projectPath(project.id, 'project-overview'));
        return;
      }
      // 「等待期间人有没有导航走」由这里判断（模块不读路由）；出发项目不另传：平台层没有正在显示的项目，模块回滚到本标签页的认知值。
      const result = await switchProject(project, {
        stayed: () => currentPath() === fromPath,
        go: () => {
          cacheProjects([project]);
          navigate(projectPath(project.id, 'project-overview'));
        },
      });
      if (result.outcome === 'failed' && !result.moved) notify(describeError(result.error, language), 'error');
    } finally {
      enteringRef.current = false;
      setActingId(null);
    }
  };

  const askArchive = (project: Project) =>
    setConfirm({
      title: copy.confirm.archiveTitle(project.name),
      description: copy.confirm.archiveDesc,
      confirmLabel: copy.confirm.archiveLabel,
      danger: true,
      run: async () => {
        await projectsApi.archive(project.id);
        await reload();
        if (project.id === currentProjectId) {
          notifyProjectChanged({ id: project.id, name: project.name });
        }
        notify(copy.toasts.archived(project.name), 'warning');
      },
    });

  const askRestore = (project: Project) =>
    setConfirm({
      title: copy.confirm.restoreTitle(project.name),
      description: copy.confirm.restoreDesc,
      confirmLabel: copy.confirm.restoreLabel,
      run: async () => {
        await projectsApi.restore(project.id);
        await reload();
        if (project.id === currentProjectId) {
          notifyProjectChanged({ id: project.id, name: project.name });
        }
        notify(copy.toasts.restored(project.name), 'success');
      },
    });

  const askDelete = (project: Project) => {
    const isEn = language === 'en';
    setConfirm({
      title: isEn ? `Delete project "${project.name}"` : `删除项目「${project.name}」`,
      description: isEn
        ? 'The project and its memberships will be removed permanently. This cannot be undone.'
        : '删除后项目与成员关系将一并移除，且不可恢复。',
      confirmLabel: isEn ? 'Delete project' : '删除项目',
      danger: true,
      run: async () => {
        const wasCurrent = project.id === currentProjectId;
        try {
          await projectsApi.remove(project.id);
        } catch (err) {
          // 404 视为已被删除（并发删除），仍然刷新列表；其余错误交给确认弹窗展示。
          if (!(err instanceof ApiError) || err.status !== 404) throw err;
        }
        // 项目已不存在：移出项目层缓存，退回它的深链时不会再先闪一下旧数据。
        dropCachedProject(project.id);
        await reload();
        // 删掉当前项目后服务端会清空 currentProjectId：广播让顶栏与 composition 以接口结果为准回落。
        if (wasCurrent) notifyProjectChanged({ id: '', name: '' });
        notify(isEn ? `"${project.name}" deleted` : `「${project.name}」已删除`, 'warning');
      },
    });
  };

  const createProject = async (draft: ProjectCreateDraft) => {
    const wasEmpty = !currentProjectId;
    const project = await projectsApi.create(draft);
    await reload();
    // 新手指引：项目创建成功（列表已刷新）后通知引导切换到最终完成步。
    window.dispatchEvent(new CustomEvent(ONBOARDING_PROJECT_CREATED_EVENT));
    // 第一个项目创建后服务端会自动设为当前项目：同步顶栏、侧栏与模型列表。
    if (wasEmpty) notifyProjectChanged({ id: project.id, name: project.name });
    notify(copy.toasts.created(project.name), 'success');
  };

  const updateProject = async (id: string, draft: ProjectEditDraft) => {
    try {
      const project = await projectsApi.update(id, draft);
      await reload();
      if (project.id === currentProjectId) {
        notifyProjectChanged({ id: project.id, name: project.name });
      }
      notify(copy.toasts.updated(project.name), 'success');
    } catch (err) {
      // WHTEST-1478：项目已不在服务端（重启 / 快照丢失 / 被他人删除）——刷新列表去掉过期行，
      // 抽屉继续展示双语提示；不吞错，让调用方仍走 describeError 的 projectMissing 映射。
      if (err instanceof ApiError && err.code === 'project_not_found') {
        dropCachedProject(id);
        await reload();
      }
      throw err;
    }
  };

  const replaceMembers = async (id: string, members: ProjectMemberDraft[]) => {
    try {
      const res = await projectsApi.replaceMembers(id, members);
      await reload();
      notify(copy.toasts.membersSaved(res.projectName || id), 'success');
    } catch (err) {
      if (err instanceof ApiError && err.code === 'project_not_found') {
        dropCachedProject(id);
        await reload();
      }
      throw err;
    }
  };

  const updatePolicy = async (id: string, policy: ProjectPolicy) => {
    try {
      const project = await projectsApi.updatePolicy(id, policy);
      await reload();
      if (project.id === currentProjectId) {
        notifyProjectChanged({ id: project.id, name: project.name });
      }
      notify(copy.toasts.policySaved(project.name), 'success');
    } catch (err) {
      if (err instanceof ApiError && err.code === 'project_not_found') {
        dropCachedProject(id);
        await reload();
      }
      throw err;
    }
  };

  const resetFilters = () => {
    setStatus('all');
    setKeyword('');
    // 重置含排序：回默认（状态优先 + 创建时间倒序）并同步偏好，选择器跟随回默认序。
    setSort(DEFAULT_PROJECT_SORT);
    writeProjectSort(user?.id, DEFAULT_PROJECT_SORT);
    setPage(1);
  };

  return (
    <div className="page page-projects" data-page="projects">
      <header className="page-head">
        <div>
          <h1 className="page-title">{copy.pageTitle}</h1>
        </div>
        <div className="page-actions">
          <Button htmlType="button" onClick={() => void reload()} disabled={loading}>
            <RefreshCcw size={15} /> {loading ? copy.refreshing : copy.refresh}
          </Button>
          {canCreate ? (
            <Button
              htmlType="button"
              onClick={() => setDialog({ mode: 'create', initialTab: 'basic' })}
              data-onboarding="project-create-button"
             type="primary">
              <FolderPlus size={15} /> {copy.createProject}
            </Button>
          ) : null}
        </div>
      </header>

      <ProjectsToolbar
        status={status}
        keyword={keyword}
        view={view}
        onViewChange={changeView}
        summary={data?.summary}
        onStatusChange={changeStatus}
        onKeywordChange={changeKeyword}
      />

      {error ? <ProjectsError message={error} onRetry={() => void reload()} /> : null}

      {loading && !data ? (
        <section className="projects-grid-section" aria-label={copy.projectsListAria}>
          <ProjectsSkeleton />
        </section>
      ) : null}

      {data && projects.length === 0 ? (
        <section className="panel projects-panel" aria-label={copy.projectsListAria}>
          <ProjectsEmpty
            filtered={filtered}
            canCreate={canCreate}
            onCreate={() => setDialog({ mode: 'create', initialTab: 'basic' })}
            onReset={resetFilters}
          />
        </section>
      ) : null}

      {projects.length > 0 ? (
        <section
          className="projects-grid-section"
          aria-label={copy.projectsListAria}
          aria-busy={loading}
          data-view={view}
        >
          {view === 'list' ? (
            <ProjectsList
              projects={projectPage.items}
              sort={sort}
              onSortChange={changeSort}
              currentUser={user}
              membersByProject={data?.membersByProject}
              actingId={actingId}
              canEdit={canEdit}
              canArchive={canArchive}
              canDelete={canDelete}
              canManageMembers={canManageMembers}
              canManagePolicy={canManagePolicy}
              onEdit={(project) =>
                setDialog({ mode: 'edit', project, initialTab: canEdit ? 'basic' : 'tools' })
              }
              onMembers={(project) => setDialog({ mode: 'edit', project, initialTab: 'members' })}
              onArchive={askArchive}
              onRestore={askRestore}
              onDelete={askDelete}
              onEnter={(project) => void enterProject(project)}
            />
          ) : (
            <ProjectsTable
              projects={projectPage.items}
              currentUser={user}
              membersByProject={data?.membersByProject}
              actingId={actingId}
              canEdit={canEdit}
              canArchive={canArchive}
              canDelete={canDelete}
              canManageMembers={canManageMembers}
              canManagePolicy={canManagePolicy}
              onEdit={(project) =>
                setDialog({ mode: 'edit', project, initialTab: canEdit ? 'basic' : 'tools' })
              }
              onMembers={(project) => setDialog({ mode: 'edit', project, initialTab: 'members' })}
              onArchive={askArchive}
              onRestore={askRestore}
              onDelete={askDelete}
              onEnter={(project) => void enterProject(project)}
            />
          )}
        </section>
      ) : null}

      {/* 两视图共用的分页条（components/AppPagination，视觉规格在 Pagination.css）：
          页码 + 总数 + 每页条数下拉；列表选项由全局分页封装统一，卡片流单独用 9 / 15 / 30 / 60 / 90。
          列表为空时不渲染。 */}
      {projectPage.total > 0 ? (
        <AppPagination
          className="projects-pagination"
          current={projectPage.page}
          total={projectPage.total}
          pageSize={projectPage.pageSize}
          pageSizeOptions={isListView ? undefined : PROJECT_CARD_PAGE_SIZE_OPTIONS}
          showSizeChanger
          showTotal={(total, range) => copy.paginationTotal(range[0], range[1], total)}
          onChange={(nextPage, nextPageSize) => {
            if (nextPageSize !== activePageSize) {
              if (isListView) {
                setListPageSize(nextPageSize);
              } else {
                setCardPageSize(nextPageSize);
              }
              setPage(1);
              return;
            }
            setPage(nextPage);
          }}
        />
      ) : null}

      {/* 页面级插件扩展区：插件可向「项目管理」页追加页签 / 区块 */}
      <Slot id="page.tab" contextData={{ page: 'projects' }} />

      {dialog ? (
        <ProjectDialog
          key={
            dialog.mode === 'edit'
              ? `edit:${dialog.project.id}:${dialog.initialTab}`
              : `create:${dialog.initialTab}`
          }
          mode={dialog.mode}
          project={dialog.mode === 'edit' ? dialog.project : null}
          initialMembers={
            dialog.mode === 'edit' ? data?.membersByProject?.[dialog.project.id] : undefined
          }
          initialTab={dialog.initialTab}
          canEditBasic={dialog.mode === 'create' ? canCreate : canEdit}
          canArchive={canArchive}
          canManageMembers={canManageMembers}
          canManagePolicy={canManagePolicy}
          currentUser={user}
          onClose={() => setDialog(null)}
          onCreate={createProject}
          onUpdate={updateProject}
          onReplaceMembers={replaceMembers}
          onUpdatePolicy={updatePolicy}
        />
      ) : null}

      {confirm ? <ConfirmDialog spec={confirm} onClose={() => setConfirm(null)} /> : null}

      <ToastHost items={toasts} onDismiss={dismiss} />
    </div>
  );
}
