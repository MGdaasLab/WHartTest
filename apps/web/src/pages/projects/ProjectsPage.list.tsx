/** 项目列表视图（表格）：与卡片流共用同一份数据、能力位与动作回调，只换渲染形态。 */
import type { AuthUser } from "../../host/AuthProvider";
import { useTheme } from "../../host/ThemeProvider";
import { UserAvatar } from "../../host/UserAvatar";
import { AppTable } from "../../components";
import { projectPath } from "../../projectRouteMeta";
import { APP_BASE } from "../../router";
import { formatFullTimestamp, formatShortTimestamp } from "../../lib/format";
import { resolveOwnerAvatarIdentity } from "./ProjectsPage.ownerAvatar";
import {
  compareProjects,
  projectSortFromTableSorter,
  type ProjectSort,
  type ProjectSortKey,
} from "./ProjectsPage.listing";
import { PROJECTS_COPY } from "./ProjectsPage.i18n";
import type { Project, ProjectMember } from "./ProjectsPage.types";
import { Button, Tag, type TableProps } from "antd";

/** 受控排序方向 → antd 列的 sortOrder（不在该列上排序时给 null，表头不显示方向箭头）。 */
function tableSortOrder(key: ProjectSortKey, sort: ProjectSort): "ascend" | "descend" | null {
  if (sort.key !== key) return null;
  return sort.dir === "asc" ? "ascend" : "descend";
}

interface ProjectActionItem {
  key: string;
  label: string;
  disabled?: boolean;
  danger?: boolean;
  onClick: () => void;
}


export interface ProjectsListProps {
  projects: Project[];
  currentUser?: AuthUser | null;
  /** 成员接口返回的成员表（事实来源），负责人头像与卡片走同一份口径。 */
  membersByProject?: Record<string, ProjectMember[]>;
  actingId: string | null;
  /** 排序状态在页面级、两视图共用（ProjectsPage.listing）；列表视图表头是唯一的排序入口。 */
  sort: ProjectSort;
  onSortChange: (next: ProjectSort) => void;
  /** 与卡片同一组能力位：编辑（含只管策略的入口）、成员、归档 / 恢复、删除互不隐含。 */
  canEdit: boolean;
  canArchive: boolean;
  canDelete: boolean;
  canManageMembers: boolean;
  canManagePolicy: boolean;
  onEdit: (project: Project) => void;
  onMembers: (project: Project) => void;
  onArchive: (project: Project) => void;
  onRestore: (project: Project) => void;
  onDelete: (project: Project) => void;
  onEnter: (project: Project) => void;
}

export function ProjectsList({
  projects,
  currentUser,
  membersByProject,
  actingId,
  sort,
  onSortChange,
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
}: ProjectsListProps) {
  const { language } = useTheme();
  const copy = PROJECTS_COPY[language];
  const deleteActionLabel = language === "en" ? "Delete" : "删除";

  // antd 表头点击 → 页面级排序状态（白名单外的输入一律回默认，ProjectsPage.listing）：
  // 升 → 降循环，清除 / 未知输入回「更新时间降序」默认；数据本身已由页面按同一排序排好，这里只回传状态。
  const handleSortChange: TableProps<Project>["onChange"] = (_pagination, _filters, sorter) => {
    const next = Array.isArray(sorter) ? sorter[0] : sorter;
    // antd6：field 来自 dataIndex、columnKey 来自 key；两级兜底防任一缺失时静默回默认。
    const field = next?.field ?? next?.columnKey ?? next?.column?.key;
    const order = next?.order;
    // antd 的点击循环是 升 → 降 → 清除：「更新时间」列初始即受控降序（默认排序），第一击就到
    // 「清除」（order undefined，且取消分支的载荷连列身份都是 undefined）。若把它归回默认，
    // 列会永远钉在降序、循环卡死（t-1272）。本页单列排序，「清除」只可能落在当前排序列上——
    // 统一按「点击切换方向」翻转；点其它列时 antd 给 ascend，走白名单映射。
    if (order === undefined) {
      onSortChange({ key: sort.key, dir: sort.dir === "asc" ? "desc" : "asc" });
      return;
    }
    onSortChange(projectSortFromTableSorter(field, order));
  };

  const columns: NonNullable<TableProps<Project>["columns"]> = [
    {
      title: copy.table.project,
      key: "name",
      // antd6 onChange 回传的 sorter.field 只取 dataIndex（不再回退 key）：缺失时排序点击会静默回落默认，
      // 因此可排序的列必须显式给 dataIndex（t-1272 返工根因）。
      dataIndex: "name",
      sorter: (a, b) => compareProjects(a, b, { key: "name", dir: "asc" }),
      sortOrder: tableSortOrder("name", sort),
      onHeaderCell: () => ({ "aria-label": copy.sortNameAria }),
      render: (_, project) => {
        const acting = actingId === project.id;
        const archived = project.status === "archived";
        return (
          <div className="projects-name projects-list-name">
            <a
              className="projects-name-link projects-name-text"
              href={`${APP_BASE}${projectPath(project.id, "project-overview")}`}
              title={copy.table.enterTitle(project.name)}
              aria-disabled={acting || undefined}
              onClick={(event) => {
                // 与卡片名称链接同一语义：修饰键保留浏览器默认行为，普通左键经唯一入口进入项目。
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
            <Tag
              color={archived ? "error" : "success"}
              className={archived ? "status status--danger" : "status status--success"}
            >
              {copy.statusLabels[project.status]}
            </Tag>
          </div>
        );
      },
    },
    {
      title: copy.table.owner,
      key: "owner",
      width: 180,
      render: (_, project) => {
        // 负责人头像与卡片同一叶子口径（WHTEST-1249）：身份整份来自 ProjectsPage.ownerAvatar。
        const ownerAvatar = resolveOwnerAvatarIdentity(
          project,
          membersByProject?.[project.id],
          currentUser,
        );
        return (
          <span className="projects-list-owner" title={ownerAvatar.displayName}>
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
            <span className="projects-owner-name">{ownerAvatar.displayName}</span>
          </span>
        );
      },
    },
    {
      title: copy.table.createdAt,
      key: "createdAt",
      dataIndex: "createdAt",
      width: 150,
      sorter: (a, b) => compareProjects(a, b, { key: "createdAt", dir: "asc" }),
      sortOrder: tableSortOrder("createdAt", sort),
      onHeaderCell: () => ({ "aria-label": copy.sortCreatedAtAria }),
      render: (_, project) => (
        // 创建时间（t-1319）与更新时间同一时间口径：本地时区紧凑文案上屏，完整文案做 hover 提示。
        <span className="projects-list-time" title={formatFullTimestamp(project.createdAt)}>
          {formatShortTimestamp(project.createdAt)}
        </span>
      ),
    },
    {
      title: copy.table.updatedAt,
      key: "updatedAt",
      dataIndex: "updatedAt",
      width: 150,
      sorter: (a, b) => compareProjects(a, b, { key: "updatedAt", dir: "asc" }),
      sortOrder: tableSortOrder("updatedAt", sort),
      onHeaderCell: () => ({ "aria-label": copy.sortUpdatedAtAria }),
      render: (_, project) => (
        // 最近时间与卡片完全同口径（fix-proj-time）：本地时区紧凑文案上屏，完整文案做 hover 提示，原始串不直接上屏。
        <span className="projects-list-time" title={formatFullTimestamp(project.updatedAt)}>
          {formatShortTimestamp(project.updatedAt)}
        </span>
      ),
    },
    {
      title: copy.table.actions,
      key: "actions",
      width: 280,
      align: "center" as const,
      render: (_, project) => {
        const acting = actingId === project.id;
        const archived = project.status === "archived";
        // 能力位与卡片完全同一组、回调就是页面传入的同一批：这里只做显隐，不做任何权限判断。
        const actionItems: ProjectActionItem[] = [];
        if (canEdit || canManagePolicy) {
          actionItems.push({
            key: "edit",
            label: copy.table.edit,
            disabled: acting,
            onClick: () => onEdit(project),
          });
        }
        if (canManageMembers) {
          actionItems.push({
            key: "members",
            label: copy.table.membersBtn,
            disabled: acting,
            onClick: () => onMembers(project),
          });
        }
        if (canArchive) {
          if (archived) {
            actionItems.push({
              key: "restore",
              label: copy.table.restore,
              disabled: acting,
              onClick: () => onRestore(project),
            });
          } else {
            actionItems.push({
              key: "archive",
              label: copy.table.archive,
              disabled: acting,
              onClick: () => onArchive(project),
            });
          }
        }
        if (canDelete) {
          actionItems.push({
            key: "delete",
            label: deleteActionLabel,
            danger: true,
            disabled: acting,
            onClick: () => onDelete(project),
          });
        }
        // 操作全部行内展示（默认尺寸文本按钮），不收纳到「更多」菜单。
        return (
          <div className="projects-list-actions">
            {actionItems.map((item) => (
              <Button
                key={item.key}
                className={item.danger ? "projects-list-action btn-text-danger" : "projects-list-action"}
                htmlType="button"
                disabled={acting}
                danger={item.danger === true}
                onClick={item.onClick}
                variant="text"
                color="default"
              >
                {item.label}
              </Button>
            ))}
          </div>
        );
      },
    },
  ];

  // 表头吸顶（上滑冻结）：走 antd 官方 sticky——表头被 rc-table 拆成独立 .ant-table-header 容器 div，
  // position: sticky 落在普通 div 上，Chromium 行为正确。纯 CSS sticky th 在 antd6 / Chromium 下会把
  // 表头位移 top 值（未滚动即错位到数据行下方，t-1266 返工根因），严禁改回。
  // offsetHeader 96px = 页头(top 0、实高 64) + 工具条(top 64、实高 32) 之下；滚动口是 .page（白卡滚动容器）。
  return (
    <AppTable<Project>
      className="projects-list-table"
      rowKey="id"
      columns={columns}
      dataSource={projects}
      tableLayout="fixed"
      onChange={handleSortChange}
      sticky={{ offsetHeader: 96 }}
    />
  );
}
