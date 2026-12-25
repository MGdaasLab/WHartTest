/**
 * 版本控制页的展示组件与纯函数：状态标签、完整 SHA、复制按钮、锚点 chip、版本表格、时间线、对比弹窗的默认对。
 * 文案一律取自 VersionsPage.copy.ts（状态文案取 shellCopy.versionStatus），这里不出现硬编码文案。
 * 行内给哪些动作在 VersionsPage.actions.ts（表格只渲染它的结论）；两个版本的锚点怎样对齐成行在 VersionsPage.compare.ts。
 */
import { Fragment, type HTMLAttributes } from 'react';
import { shellCopy } from '../../../host/i18n';
import { useTheme } from '../../../host/ThemeProvider';
import { formatOperationTs } from '../../security/OperationLogs.api';
import type { Anchor, Version, VersionStatus } from '../shared/types';
import { rowActionsFor, type RowAction, type RowApiAction } from './VersionsPage.actions';
import { versionsCopy } from './VersionsPage.copy';
import { Button, Dropdown, Tag, type MenuProps, type TableProps } from 'antd';
import { AppTable as Table, textSorter, timestampSorter } from "../../../components/table";
import { AppIcon } from '../../../components/icon';
import { Archive, Edit, Ellipsis, Eye, Lock, LockOpen, RefreshCcw, Rocket, Trash2, type LucideIcon } from 'lucide-react';



const ACTION_ICONS: Record<RowAction, LucideIcon> = {
  detail: Eye,
  edit: Edit,
  sync: RefreshCcw,
  lock: Lock,
  unlock: LockOpen,
  release: Rocket,
  archive: Archive,
  delete: Trash2,
};

/* ---------- 纯函数 ---------- */

/** 引用的短名：去掉 `refs/heads/` 与 `refs/tags/` 前缀；完整引用名由调用方放进 title。 */
export function refLabel(ref: string): string {
  return ref.replace(/^refs\/(?:heads|tags)\//, '');
}

export function shortSha(sha: string | null | undefined): string {
  return (sha ?? '').slice(0, 7);
}

/** 锚点对齐键（§8.5）：按 `repoId`；`repoId` 为空（仓库已解除关联）按 `repoUrl`。 */
export function anchorKey(anchor: Pick<Anchor, 'repoId' | 'repoUrl'>): string {
  return anchor.repoId ?? `url:${anchor.repoUrl}`;
}

/** 逐行结果与版本锚点的对齐键：同仓库同引用。 */
export function probeKey(row: { repoId: string | null; ref: string }): string {
  return `${row.repoId ?? ''}\u0000${row.ref}`;
}

/**
 * 对比弹窗的默认对（§8.5）：当前版本 + 列表中紧邻的更早一个（列表按创建时间降序，任意状态）；
 * 当前版本已是最早的则取紧邻的更晚一个；没有当前版本取前两个；只有一个版本时两侧相同。
 */
export function defaultComparePair(
  versions: readonly Version[],
  currentId: string | null,
): { fromId: string; toId: string } | null {
  if (versions.length === 0) return null;
  const index = currentId ? versions.findIndex((item) => item.id === currentId) : -1;
  if (index >= 0) {
    const earlier = versions[index + 1];
    if (earlier) return { fromId: earlier.id, toId: versions[index].id };
    const later = versions[index - 1];
    if (later) return { fromId: versions[index].id, toId: later.id };
    return { fromId: versions[index].id, toId: versions[index].id };
  }
  const to = versions[0];
  const from = versions[1] ?? to;
  return { fromId: from.id, toId: to.id };
}

/* ---------- 原子组件 ---------- */

/** 状态 → 全局 .status 色调（theme.css）：进行中 = 强调、已锁定 = 警告、已发布 = 成功、已归档 = 中性（与顶栏切换器同一套色）。 */
const STATUS_VARIANT: Record<VersionStatus, string> = {
  active: 'status--accent',
  locked: 'status--warning',
  released: 'status--success',
  archived: 'status--default',
};
const STATUS_TAG_COLOR: Record<VersionStatus, 'processing' | 'warning' | 'success' | 'default'> = {
  active: 'processing',
  locked: 'warning',
  released: 'success',
  archived: 'default',
};

/**
 * 状态标签：全局 .status--sm（theme.css；shared.css 的私有 .pc-status 已按 UI-DESIGN-SPEC §4.6 收敛删除）。
 * 表外的状态原样显示状态值；查表只认自有键（写法同 rowActions）。
 */
export function StatusTag({ status }: { status: VersionStatus }) {
  const { language } = useTheme();
  const labels = shellCopy(language).versionStatus;
  return (
    <Tag color={STATUS_TAG_COLOR[status]} className={`status status--sm ${STATUS_VARIANT[status]}`}>{Object.prototype.hasOwnProperty.call(labels, status) ? labels[status] : status}</Tag>
  );
}

/**
 * SHA 文本：等宽、单击即整段选中（`user-select: all`）。默认展示完整值；`short` 展示 7 位短名、
 * title 给完整值——固定列宽的表格里完整 SHA（约 300px，nowrap）会溢出画进相邻列，与邻列内容叠字
 * （弹窗锚点表 2026-12-10 迁 antd 固定列宽起），完整值经 title / 行尾复制按钮可达。
 */
export function ShaText({ sha, muted = false, short = false }: { sha: string; muted?: boolean; short?: boolean }) {
  return (
    <span
      className={`pc-mono versions-sha${muted ? ' versions-sha--muted' : ''}${short ? ' versions-sha--short' : ''}`}
      title={short ? sha : undefined}
    >
      {short ? shortSha(sha) : sha}
    </span>
  );
}

export interface CopyButtonProps {
  /** title 与 aria-label：说明复制的是什么。 */
  label: string;
  disabled?: boolean;
  onCopy: () => void;
}

/** 行尾的复制图标按钮（剪贴板写入由调用方经 lib/clipboard.ts 的 copyText 完成）。 */
export function CopyButton({ label, disabled = false, onCopy }: CopyButtonProps) {
  return (
    <Button
      htmlType="button"
      className="btn btn-sm btn-ghost versions-copy"
      title={label}
      aria-label={label}
      disabled={disabled}
      onClick={onCopy}
     type="text" size="small">
      <svg className="ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
        <rect x="9" y="9" width="11" height="11" rx="2" />
        <path d="M5 15V6a2 2 0 0 1 2-2h9" />
      </svg>
    </Button>
  );
}

/** 列表里的锚点 chip：「仓名 · 引用 @ 7 位 SHA」，title 给仓库地址、完整引用名与完整 SHA。
    仓名是唯一省略号的部分（VersionsPage.css 覆盖共用 .pc-chip 的定宽上限），「引用 @ 提交号」永不截断；
    中点跟着仓名一起裁——窄列里仓名被压成 0 时，不留下一个悬挂的「·」。 */
export function AnchorChip({ anchor }: { anchor: Anchor }) {
  return (
    <span className="pc-chip versions-anchor" title={`${anchor.repoUrl} ${anchor.ref} ${anchor.sha}`}>
      <span className="versions-anchor-repo">
        {anchor.repoName}
        {' ·'}
      </span>
      <span className="versions-anchor-meta">
        {refLabel(anchor.ref)}
        {' @ '}
        <span className="pc-mono">{shortSha(anchor.sha)}</span>
      </span>
    </span>
  );
}

/* ---------- 时间线（详情弹窗） ---------- */

/** 已发生的生命周期事件：创建 / 锁定 / 发布 / 归档，各带人与时间；未发生的不渲染。 */
export function VersionTimeline({ version }: { version: Version }) {
  const { language, dateFormat } = useTheme();
  const labels = versionsCopy(language).detail.timeline;
  const at = (iso: string) => formatOperationTs(iso, dateFormat);
  const events = [
    { label: labels.created, value: [version.createdByName, at(version.createdAt)].filter(Boolean).join(' · ') },
    version.lockedAt
      ? { label: labels.locked, value: [version.lockedByName, at(version.lockedAt)].filter(Boolean).join(' · ') }
      : null,
    version.releasedAt ? { label: labels.released, value: at(version.releasedAt) } : null,
    version.archivedAt ? { label: labels.archived, value: at(version.archivedAt) } : null,
  ].filter((event): event is { label: string; value: string } => event !== null);
  return (
    <dl className="kv versions-timeline">
      {events.map((event) => (
        <Fragment key={event.label}>
          <dt>{event.label}</dt>
          <dd>{event.value}</dd>
        </Fragment>
      ))}
    </dl>
  );
}

/* ---------- 版本表格 ---------- */

export interface VersionsTableProps {
  versions: Version[];
  /** 我正在看的版本（浏览器本地偏好）；已归档的版本同样可以是当前版本（归档不影响选择）。只作当前行浅底，不再有选择列。 */
  currentId: string | null;
  /** 有 project.version.manage 才渲染行内的写动作；「详情」对所有用户开放，操作列常驻。 */
  canVersion: boolean;
  /** 同步在途的版本 id（集合）：该行的同步按钮禁用并标 aria-busy，别的行照常。 */
  syncing: readonly string[];
  onDetail: (version: Version) => void;
  onEdit: (version: Version) => void;
  /** 行内走接口的动作（同步 / 锁定 / 解锁 / 发布 / 归档 / 删除）：页面决定各自的落点（同步直接执行，锁定经锚点核对弹窗，其余经确认框）。 */
  onAction: (action: RowApiAction, version: Version) => void;
}

export function VersionsTable({
  versions,
  currentId,
  canVersion,
  syncing,
  onDetail,
  onEdit,
  onAction,
}: VersionsTableProps) {
  const { language, dateFormat } = useTheme();
  const copy = versionsCopy(language);
  const { columns, ...table } = copy.table;
  const syncingIds = new Set(syncing);
  const statusLabels = shellCopy(language).versionStatus;
  // 同一行的按钮是兄弟节点：key 用动作名（一行里不会重复）。按钮文案按动作名查表，同样只认自有键（写法同 rowActions）。
  const actionButton = (version: Version, action: RowAction) =>
    action === 'detail' ? (
      <Button key={action} htmlType="button" className="btn btn-sm btn-ghost" onClick={() => onDetail(version)} type="text" size="small">
        {table.detail}
      </Button>
    ) : action === 'edit' ? (
      <Button key={action} htmlType="button" className="btn btn-sm btn-ghost" onClick={() => onEdit(version)} type="text" size="small">
        {table.edit}
      </Button>
    ) : action === 'sync' ? (
      // 同步不经确认框、直接执行；在途时该行禁用并标 aria-busy（同一版本同时只有一条在跑），别的行照常可点。
      <Button
        key={action}
        htmlType="button"
        className="btn btn-sm btn-ghost"
        disabled={syncingIds.has(version.id)}
        aria-busy={syncingIds.has(version.id)}
        onClick={() => onAction(action, version)}
        type="text"
        size="small"
      >
        {table.sync}
      </Button>
    ) : (
      // 删除不可恢复：行内按危险操作着色，样式在 VersionsPage.css 的 .versions-delete。
      <Button
        key={action}
        htmlType="button"
        className={action === 'delete' ? 'btn btn-sm btn-ghost versions-delete' : 'btn btn-sm btn-ghost'}
        onClick={() => onAction(action, version)}
        type="text"
        size="small"
      >
        {Object.prototype.hasOwnProperty.call(table, action) ? table[action] : action}
      </Button>
    );

  // 超过 3 个行动作时收进 Dropdown；3 个及以下保持平铺，少一步直达。
  const actionMenuItems = (version: Version, actions: readonly RowAction[]): NonNullable<MenuProps['items']> =>
    actions.map((action) => ({
      key: action,
      label:
        action === 'detail'
          ? table.detail
          : action === 'edit'
            ? table.edit
            : action === 'sync'
              ? table.sync
              : Object.prototype.hasOwnProperty.call(table, action)
                ? table[action]
                : action,
      icon: <AppIcon icon={ACTION_ICONS[action]} size={14} />,
      danger: action === 'delete',
      disabled: action === 'sync' && syncingIds.has(version.id),
      onClick: () => {
        if (action === 'detail') onDetail(version);
        else if (action === 'edit') onEdit(version);
        else onAction(action, version);
      },
    }));

  const tableColumns: TableProps<Version>['columns'] = [
    {
      title: columns.version,
      key: 'version',
      className: 'versions-col-version',
      sorter: textSorter<Version>((version) => version.name),
      render: (_, version) => (
        <div className="versions-cell">
          <span className="ellipsis-title ellipsis-title--xs" title={version.name}>
            {version.name}
          </span>
          {/* 状态徽标的窄屏呈现（≤1360 状态列收起，CSS 切换两种呈现，DOM 只此一份）：版本格第二行 = 徽标 + 备注
              （没有备注就只有徽标），第一行只留版本名——长名不因徽标被挤；宽屏 sub-line 是 display:contents，
              备注提升为第二行、徽标隐藏，与旧结构同形。 */}
          <div className="versions-sub-line">
            <span className="versions-name-status">
              <StatusTag status={version.status} />
            </span>
            {version.note ? (
              <span className="versions-note-line" title={version.note}>
                {version.note}
              </span>
            ) : null}
          </div>
        </div>
      ),
    },
    {
      title: columns.status,
      key: 'status',
      className: 'versions-col-status',
      sorter: textSorter<Version>((version) =>
        Object.prototype.hasOwnProperty.call(statusLabels, version.status)
          ? statusLabels[version.status]
          : version.status,
      ),
      render: (_, version) => <StatusTag status={version.status} />,
    },
    {
      title: columns.anchors,
      key: 'anchors',
      className: 'versions-col-anchors',
      sorter: textSorter<Version>((version) =>
        version.anchors
          .map((anchor) => `${anchor.repoName} ${refLabel(anchor.ref)} ${anchor.sha}`)
          .join(' '),
      ),
      render: (_, version) =>
        version.anchors.length ? (
          <div className="versions-anchors">
            {version.anchors.map((anchor) => (
              <AnchorChip key={anchorKey(anchor)} anchor={anchor} />
            ))}
          </div>
        ) : (
          <span className="versions-muted">{copy.noAnchors}</span>
        ),
    },
    {
      title: columns.created,
      key: 'created',
      className: 'versions-col-created',
      sorter: timestampSorter<Version>((version) => version.createdAt),
      render: (_, version) => (
        <span className="versions-time">
          {[version.createdByName, formatOperationTs(version.createdAt, dateFormat)].filter(Boolean).join(' · ') || '—'}
        </span>
      ),
    },
    {
      title: columns.actions,
      key: 'actions',
      align: 'center' as const,
      className: 'versions-col-actions',
      render: (_, version) => {
        const actions = rowActionsFor(version.status, canVersion);
        const visibleActions = actions.length > 3 ? actions.slice(0, 3) : actions;
        const overflowActions = actions.length > 3 ? actions.slice(3) : [];
        return (
          <div className="row-actions">
            {visibleActions.map((action) => actionButton(version, action))}
            {overflowActions.length > 0 ? (
              <Dropdown
                menu={{ items: actionMenuItems(version, overflowActions) }}
                trigger={['click']}
                placement="bottomRight"
              >
                <Button
                  htmlType="button"
                  aria-label={`${columns.actions}: ${version.name}`}
                  title={`${columns.actions}: ${version.name}`}
                  icon={<AppIcon icon={Ellipsis} size={14} />}
                  type="text"
                  size="small"
                />
              </Dropdown>
            ) : null}
          </div>
        );
      },
    },
  ];

  return (
    <div className="table-wrap">
      <Table<Version>
        className="table versions-table"
        rowKey="id"
        columns={tableColumns}
        dataSource={versions}
        pagination={false}
        tableLayout="fixed"
        scroll={{ x: '100%', y: '100%' }}
        rowClassName={(version) => (version.id === currentId ? 'is-current' : '')}
        onRow={(version) =>
          ({ 'data-version': version.id, 'data-status': version.status } as HTMLAttributes<HTMLElement>)
        }
      />
    </div>
  );
}
