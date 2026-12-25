/** 项目列表工具条与 3 列项目卡片网格（含卡片快捷操作）。卡片流与列表视图共用同一排序与分页状态，渲染的是页面传入的已排序切片（ProjectsPage.listing）。 */
import type { AuthUser } from "../../host/AuthProvider";
import { useTheme } from "../../host/ThemeProvider";
import { UserAvatar } from "../../host/UserAvatar";
import { projectPath } from "../../projectRouteMeta";
import { APP_BASE } from "../../router";
import { formatFullTimestamp, formatShortTimestamp } from "../../lib/format";
import { AppIcon } from "../../components/icon";
import { resolveMemberCount } from "./ProjectsPage.api";
import { resolveOwnerAvatarIdentity } from "./ProjectsPage.ownerAvatar";
import { PROJECTS_COPY, type ProjectsCopy } from "./ProjectsPage.i18n";
import {
  type Project,
  type ProjectMember,
  type ProjectStatusFilter,
  type ProjectSummary,
} from "./ProjectsPage.types";
import type { ProjectViewMode } from "./ProjectsPage.viewPreference";
import { Button, Card, Input, Segmented, Tag } from "antd";
import {
  Archive,
  LayoutGrid,
  List,
  PencilLine,
  RotateCcw,
  Search,
  Trash,
} from "lucide-react";
import type { LucideIcon } from "lucide-react";

const FILTER_ORDER: ProjectStatusFilter[] = ["all", "active", "archived"];
const VIEW_ORDER: ProjectViewMode[] = ["cards", "list"];

/** 视图切换用仅图标选项：可见文字退到 title 悬浮提示，双语表文案兼作各选项的可访问名。 */
const VIEW_ICONS: Record<ProjectViewMode, LucideIcon> = {
  cards: LayoutGrid,
  list: List,
};

export interface ProjectsToolbarProps {
  status: ProjectStatusFilter;
  keyword: string;
  /** 视图偏好按账号存服务端、localStorage 只作首帧缓存（ProjectsPage.viewPreference）；切换只换渲染分支，卡片流本身不动。 */
  view: ProjectViewMode;
  onViewChange: (next: ProjectViewMode) => void;
  summary?: ProjectSummary;
  onStatusChange: (next: ProjectStatusFilter) => void;
  onKeywordChange: (next: string) => void;
}

export function ProjectsToolbar({
  status,
  keyword,
  view,
  onViewChange,
  summary,
  onStatusChange,
  onKeywordChange,
}: ProjectsToolbarProps) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const countFor = (value: ProjectStatusFilter): number | null => {
    if (!summary) return null;
    if (value === "all") return summary.totalProjects;
    if (value === "active") return summary.activeProjects;
    return summary.archivedProjects;
  };
  return (
    <div className="projects-toolbar">
      <Segmented<ProjectStatusFilter>
        className="projects-segmented"
        aria-label={copy.statusFilterAria}
        value={status}
        options={FILTER_ORDER.map((value) => {
          const count = countFor(value);
          return {
            value,
            label: (
              <>
                <span>{copy.filterLabels[value]}</span>
                {count !== null ? (
                  <span className="projects-seg-cnt">{count}</span>
                ) : null}
              </>
            ),
          };
        })}
        onChange={onStatusChange}
      />
      <div className="actions">
        <Segmented<ProjectViewMode>
          className="projects-view-toggle"
          aria-label={copy.viewSwitchAria}
          value={view}
          options={VIEW_ORDER.map((value) => ({
            value,
            label: (
              <span
                title={copy.viewLabels[value]}
                aria-label={copy.viewLabels[value]}
              >
                <AppIcon icon={VIEW_ICONS[value]} size={14} />
              </span>
            ),
          }))}
          onChange={onViewChange}
        />
        <search className="projects-search">
          <Input
            className="input"
            prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
            value={keyword}
            placeholder={copy.searchPlaceholder}
            aria-label={copy.searchAria}
            onChange={(event) => onKeywordChange(event.target.value)}
          />
        </search>
      </div>
    </div>
  );
}

export interface ProjectsTableProps {
  projects: Project[];
  currentUser?: AuthUser | null;
  /** 成员接口返回的成员表（事实来源），用于与项目列表其它视图显示同一口径的成员数与负责人头像。 */
  membersByProject?: Record<string, ProjectMember[]>;
  actingId: string | null;
  /** 「编辑」按 project.edit 显隐；只持策略管理点的用户也能从「编辑」进工具 / 插件 / 模型页签。 */
  canEdit: boolean;
  /** 归档 / 恢复按 project.archive 显隐。 */
  canArchive: boolean;
  canDelete: boolean;
  /** 成员数 / 成员列表入口按 member.manage 能力位显隐（WHTEST-728：仅查看详情的用户不显示成员）。 */
  canManageMembers: boolean;
  canManagePolicy: boolean;
  onEdit: (project: Project) => void;
  onMembers: (project: Project) => void;
  onArchive: (project: Project) => void;
  onRestore: (project: Project) => void;
  onDelete: (project: Project) => void;
  onEnter: (project: Project) => void;
}

export function ProjectsTable({
  projects,
  currentUser,
  membersByProject,
  actingId,
  canEdit,
  canArchive,
  canDelete,
  canManageMembers,
  canManagePolicy,
  onEdit,
  onMembers,
  onArchive,
  onRestore,
  onDelete,
  onEnter,
}: ProjectsTableProps) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const deleteActionLabel = language === "en" ? "Delete" : "删除";
  const emptyDescLabel = language === "en" ? "No description" : "暂无项目描述";
  return (
    <div className="projects-grid">
      {projects.map((project) => (
        <ProjectCard
          key={project.id}
          project={project}
          currentUser={currentUser}
          membersByProject={membersByProject}
          acting={actingId === project.id}
          canEdit={canEdit}
          canArchive={canArchive}
          canDelete={canDelete}
          canManageMembers={canManageMembers}
          canManagePolicy={canManagePolicy}
          copy={copy}
          deleteActionLabel={deleteActionLabel}
          emptyDescLabel={emptyDescLabel}
          onEdit={onEdit}
          onMembers={onMembers}
          onArchive={onArchive}
          onRestore={onRestore}
          onDelete={onDelete}
          onEnter={onEnter}
        />
      ))}
    </div>
  );
}

interface ProjectCardProps {
  project: Project;
  currentUser?: AuthUser | null;
  membersByProject?: Record<string, ProjectMember[]>;
  acting: boolean;
  canEdit: boolean;
  canArchive: boolean;
  canDelete: boolean;
  /** 成员数 / 成员列表入口按 member.manage 能力位显隐（WHTEST-728）。 */
  canManageMembers: boolean;
  canManagePolicy: boolean;
  copy: ProjectsCopy;
  deleteActionLabel: string;
  emptyDescLabel: string;
  onEdit: (project: Project) => void;
  onMembers: (project: Project) => void;
  onArchive: (project: Project) => void;
  onRestore: (project: Project) => void;
  onDelete: (project: Project) => void;
  onEnter: (project: Project) => void;
}

function ProjectCard({
  project,
  currentUser,
  membersByProject,
  acting,
  canEdit,
  canArchive,
  canDelete,
  canManageMembers,
  canManagePolicy,
  copy,
  deleteActionLabel,
  emptyDescLabel,
  onEdit,
  onMembers,
  onArchive,
  onRestore,
  onDelete,
  onEnter,
}: ProjectCardProps) {
  const archived = project.status === "archived";
  const memberList = membersByProject?.[project.id];
  const memberCount = resolveMemberCount(project, membersByProject);
  // 负责人头像与顶栏头像 / 成员列表同源（WHTEST-1249）：取哪一份身份、形态恒为「实心 + 名字首字」都在叶子里判定。
  const ownerAvatar = resolveOwnerAvatarIdentity(
    project,
    memberList,
    currentUser,
  );
  const ownerDisplay = ownerAvatar.displayName;
  // 卡片时间一律按本地时区渲染真实时刻（ISO 输入），旧版 UTC 紧凑串也在此归一；原始串不再直接上屏。
  const updatedTimeLabel = formatShortTimestamp(project.updatedAt);
  const updatedTimeFull = formatFullTimestamp(project.updatedAt);
  return (
    <Card
      className={`projects-card${archived ? " is-archived" : ""}`}
      data-project={project.id}
      data-status={project.status}
      onClick={(event) => {
        // WHTEST-757：点击卡片任意处进入项目；卡内按钮、链接与表单控件自己处理点击，不重复触发。
        if (acting) return;
        if ((event.target as Element | null)?.closest("button, a")) return;
        onEnter(project);
      }}
    >
      <div className="projects-card-head">
        <div className="projects-card-ic" aria-hidden="true">
          <svg
            viewBox="0 0 24 24"
            width="20"
            height="20"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
            strokeLinejoin="round"
          >
            <path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />
          </svg>
        </div>

        <div className="projects-card-meta">
          <div className="projects-card-title-row">
            <div className="projects-name">
              <a
                className="projects-name-link projects-name-text"
                href={`${APP_BASE}${projectPath(project.id, "project-overview")}`}
                title={copy.table.enterTitle(project.name)}
                aria-disabled={acting || undefined}
                onClick={(event) => {
                  if (
                    event.metaKey ||
                    event.ctrlKey ||
                    event.shiftKey ||
                    event.altKey ||
                    event.button !== 0
                  ) {
                    if (acting) event.preventDefault();
                    return;
                  }
                  event.preventDefault();
                  if (!acting) onEnter(project);
                }}
              >
                {project.name}
              </a>
            </div>
            <Tag
              color={archived ? "error" : "success"}
              className={
                archived ? "status status--danger" : "status status--success"
              }
            >
              {copy.statusLabels[project.status]}
            </Tag>
          </div>
          <p
            className="projects-card-desc"
            title={project.description || undefined}
          >
            {project.description || emptyDescLabel}
          </p>
        </div>
      </div>

      <div className="projects-card-stats">
        <div className="projects-stat">
          <span className="projects-stat-lb">
            <svg
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.4"
              aria-hidden="true"
            >
              <rect x="2.25" y="2.25" width="4.75" height="4.75" rx="1" />
              <rect x="9" y="2.25" width="4.75" height="4.75" rx="1" />
              <rect x="2.25" y="9" width="4.75" height="4.75" rx="1" />
              <rect x="9" y="9" width="4.75" height="4.75" rx="1" />
            </svg>
            <span>{copy.table.modules}</span>
          </span>
          <b className="projects-stat-val">{project.modulesCount}</b>
        </div>

        <div className="projects-stat">
          <span className="projects-stat-lb">
            <svg
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.4"
              aria-hidden="true"
            >
              <rect x="2.5" y="2.25" width="11" height="11.5" rx="1.6" />
              <path
                d="M5.25 6h5.5M5.25 8.75h5.5M5.25 11.25h3.5"
                strokeLinecap="round"
              />
            </svg>
            <span>{copy.table.cases}</span>
          </span>
          <b className="projects-stat-val">{project.casesCount}</b>
        </div>

        {canManageMembers ? (
          <button
            type="button"
            className="projects-stat projects-stat--btn"
            title={copy.table.manageMembersTitle(project.name)}
            onClick={() => onMembers(project)}
          >
            <span className="projects-stat-lb">
              <svg
                viewBox="0 0 16 16"
                fill="none"
                stroke="currentColor"
                strokeWidth="1.4"
                aria-hidden="true"
              >
                <circle cx="6.25" cy="5.5" r="2.25" />
                <path d="M2.25 13a4 4 0 0 1 8 0" strokeLinecap="round" />
                <circle cx="11.25" cy="6.25" r="1.75" />
                <path
                  d="M11 9.5a3.1 3.1 0 0 1 2.75 3.25"
                  strokeLinecap="round"
                />
              </svg>
              <span>{copy.table.members}</span>
            </span>
            <b className="projects-stat-val">{memberCount}</b>
          </button>
        ) : null}
      </div>

      <div className="projects-card-foot">
        <div className="projects-card-owner" title={ownerDisplay}>
          <UserAvatar
            size="xs"
            className="projects-owner-avatar"
            avatarUrl={ownerAvatar.avatarUrl}
            avatarSeed={ownerAvatar.avatarSeed}
            userId={ownerAvatar.userId}
            email={ownerAvatar.email}
            displayName={ownerAvatar.displayName}
            role={ownerAvatar.role}
          />
          <span className="projects-owner-name">{ownerDisplay}</span>
          <span className="projects-owner-role">{copy.table.owner}</span>
        </div>
        <span className="projects-card-time" title={updatedTimeFull}>
          <svg
            viewBox="0 0 16 16"
            fill="none"
            stroke="currentColor"
            strokeWidth="1.4"
            aria-hidden="true"
          >
            <circle cx="8" cy="8" r="5.75" />
            <path
              d="M8 4.75V8l2.25 1.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
          <span>{updatedTimeLabel}</span>
        </span>
      </div>

      {canEdit || canManagePolicy || canArchive || canDelete ? (
        <div className="app-card-actions">
          <div className="app-card-actions-right">
            {canEdit || canManagePolicy ? (
              <Button
                className="app-card-action"
                htmlType="button"
                disabled={acting}
                onClick={() => onEdit(project)}
                variant="text"
                color="default"
              >
                <PencilLine size={13} />
                <span>{copy.table.edit}</span>
              </Button>
            ) : null}

            {canArchive ? (
              archived ? (
                <Button
                  className="app-card-action"
                  htmlType="button"
                  disabled={acting}
                  onClick={() => onRestore(project)}
                  variant="text"
                  color="default"
                >
                  <RotateCcw size={13} />
                  <span>{copy.table.restore}</span>
                </Button>
              ) : (
                <Button
                  className="app-card-action"
                  htmlType="button"
                  disabled={acting}
                  onClick={() => onArchive(project)}
                  variant="text"
                  color="default"
                >
                  <Archive size={13} />
                  <span>{copy.table.archive}</span>
                </Button>
              )
            ) : null}

            {canDelete ? (
              <Button
                className="app-card-action btn-text-danger"
                htmlType="button"
                disabled={acting}
                onClick={() => onDelete(project)}
                variant="text"
                color="default"
              >
                <Trash size={13} />
                <span>{deleteActionLabel}</span>
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
    </Card>
  );
}
