import { UserAvatar, useTheme, type Language } from '../../../../host';
import {
  formatLastLogin,
  type ReadableError,
  type UserRecord,
  type UserSortDir,
  type UserSortKey,
} from './usersApi';
import { formatCreatedAt } from './userCreatedAt';
import { builtinDisplayName, builtinOrgName, builtinRoleName } from '../orgs/builtinIdentityLabels';
import { Button, Tag, type TableProps } from 'antd';
import {
  AppTable as Table,
  sortDirFromTableOrder,
  tableSortOrder,
} from "../../../../components/table";
import { EmptyData } from '../../../../components/empty';

interface UserActionItem {
  key: string;
  label: string;
  danger?: boolean;
  disabled?: boolean;
  title?: string;
  onClick: () => void;
}

const SORT_DIRECTIONS: Array<'ascend' | 'descend'> = ['ascend', 'descend'];
const COLUMN_SORT_KEYS: Partial<Record<string, UserSortKey>> = {
  member: 'displayName',
  role: 'role',
  organization: 'orgName',
  status: 'status',
  createdAt: 'createdAt',
  lastLogin: 'lastLoginAt',
};


const TABLE_COPY: Record<
  Language,
  {
    colMember: string;
    colRole: string;
    colOrg: string;
    colStatus: string;
    colCreatedAt: string;
    colLastLogin: string;
    colActions: string;
    loadFailed: string;
    retry: string;
    emptyFilteredTitle: string;
    emptyTitle: string;
    emptyFilteredDesc: string;
    emptyDesc: string;
    clearFilters: string;
    unnamed: string;
    statusDisabled: string;
    statusActive: string;
    edit: string;
    enable: string;
    disable: string;
    resetPassword: string;
    delete: string;
    selfDisableTitle: string;
    selfDeleteTitle: string;
  }
> = {
  zh: {
    colMember: '成员',
    colRole: '角色',
    colOrg: '所属组织',
    colStatus: '状态',
    colCreatedAt: '创建时间',
    colLastLogin: '最近登录',
    colActions: '操作',
    loadFailed: '成员列表加载失败',
    retry: '重试',
    emptyFilteredTitle: '没有匹配的成员',
    emptyTitle: '暂无成员',
    emptyFilteredDesc: '换一个关键词，或清除筛选条件后重试。',
    emptyDesc: '新建用户后，账号会出现在这里。',
    clearFilters: '清除筛选',
    unnamed: '未命名成员',
    statusDisabled: '已停用',
    statusActive: '启用',
    edit: '编辑',
    enable: '启用',
    disable: '停用',
    resetPassword: '重置密码',
    delete: '删除',
    selfDisableTitle: '不能停用当前登录账号',
    selfDeleteTitle: '不能删除当前登录账号',
  },
  en: {
    colMember: 'Member',
    colRole: 'Role',
    colOrg: 'Organization',
    colStatus: 'Status',
    colCreatedAt: 'Created',
    colLastLogin: 'Last Login',
    colActions: 'Actions',
    loadFailed: 'Failed to load members',
    retry: 'Retry',
    emptyFilteredTitle: 'No matching members',
    emptyTitle: 'No members yet',
    emptyFilteredDesc: 'Try another keyword or clear filters.',
    emptyDesc: 'Created users will appear here.',
    clearFilters: 'Clear filters',
    unnamed: 'Unnamed member',
    statusDisabled: 'Disabled',
    statusActive: 'Active',
    edit: 'Edit',
    enable: 'Enable',
    disable: 'Disable',
    resetPassword: 'Reset Pwd',
    delete: 'Delete',
    selfDisableTitle: 'Cannot disable current account',
    selfDeleteTitle: 'Cannot delete current account',
  },
};

export interface UserTableProps {
  users: UserRecord[];
  loading: boolean;
  error: ReadableError | null;
  hasFilters: boolean;
  /** 编辑 / 启停 / 重置密码按 user.edit 显隐。 */
  canEdit?: boolean;
  /** 删除按 user.delete 显隐；两者皆无时不渲染操作列。 */
  canDelete?: boolean;
  currentUserId?: string;
  sortBy: UserSortKey;
  sortDir: UserSortDir;
  onSortChange: (sortBy: UserSortKey, sortDir: UserSortDir) => void;
  onRetry: () => void;
  onResetFilters: () => void;
  onEdit: (user: UserRecord) => void;
  onToggleStatus: (user: UserRecord) => void;
  onResetPassword: (user: UserRecord) => void;
  onDelete: (user: UserRecord) => void;
}

/** 成员表格：加载 / 错误重试 / 空态 / 数据行四种状态，使用 Ant Design Table。 */
export function UserTable({
  users,
  loading,
  error,
  hasFilters,
  canEdit = true,
  canDelete = true,
  currentUserId,
  sortBy,
  sortDir,
  onSortChange,
  onRetry,
  onResetFilters,
  onEdit,
  onToggleStatus,
  onResetPassword,
  onDelete,
}: UserTableProps) {
  const { language } = useTheme();
  const copy = TABLE_COPY[language];
  const handleTableChange: TableProps<UserRecord>['onChange'] = (_pagination, _filters, sorter) => {
    const entry = Array.isArray(sorter) ? sorter[0] : sorter;
    const order = entry?.order;
    if (!order) {
      onSortChange(sortBy, sortDir === 'asc' ? 'desc' : 'asc');
      return;
    }
    const field = entry?.columnKey ?? entry?.field ?? entry?.column?.key;
    const nextKey = COLUMN_SORT_KEYS[String(field ?? '')];
    const nextDir = sortDirFromTableOrder(order);
    if (!nextKey || !nextDir) return;
    onSortChange(nextKey, nextDir);
  };
  // 操作列：两个点都没有就不渲染，有哪个出哪些动作（前端只读 uiCapabilities，判定在服务端）。
  const hasActions = canEdit || canDelete;
  const columns: NonNullable<TableProps<UserRecord>['columns']> = [
    {
      title: copy.colMember,
      key: 'member',
      sorter: true,
      sortOrder: tableSortOrder('displayName', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) => (
        <div className="ump-user">
          <UserAvatar
            avatarUrl={user.avatarUrl}
            avatarSeed={user.avatarSeed}
            userId={user.id}
            displayName={user.displayName}
            email={user.email}
            role={user.roleLabel || user.role}
            size="md"
          />
          <span className="ump-user-copy">
            <span className="ump-user-name">{user.displayName ? builtinDisplayName(user.displayName, language) : copy.unnamed}</span>
            <span className="ump-user-mail">{user.email}</span>
          </span>
        </div>
      ),
    },
    {
      title: copy.colRole,
      key: 'role',
      width: 144,
      sorter: true,
      sortOrder: tableSortOrder('role', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) => (
        <Tag color="default" className="status no-circle">
          {builtinRoleName(user.role, user.roleLabel || user.role, language)}
        </Tag>
      ),
    },
    {
      title: copy.colOrg,
      key: 'organization',
      width: 160,
      sorter: true,
      sortOrder: tableSortOrder('orgName', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) => <span >{(user.orgName ? builtinOrgName(user.orgName, language) : '') || '—'}</span>,
    },
    {
      title: copy.colStatus,
      key: 'status',
      width: 128,
      sorter: true,
      sortOrder: tableSortOrder('status', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) =>
        user.status === 'disabled' ? (
          <Tag color="default" className={`status status--default`}>
            {copy.statusDisabled}
          </Tag>
        ) : (
          <Tag color="success" className={`status status--success`}>
            {copy.statusActive}
          </Tag>
        ),
    },
    {
      title: copy.colCreatedAt,
      key: 'createdAt',
      width: 160,
      sorter: true,
      sortOrder: tableSortOrder('createdAt', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) => <span>{formatCreatedAt(user.createdAt) || '—'}</span>,
    },
    {
      title: copy.colLastLogin,
      key: 'lastLogin',
      width: 160,
      sorter: true,
      sortOrder: tableSortOrder('lastLoginAt', sortBy, sortDir),
      sortDirections: SORT_DIRECTIONS,
      render: (_, user) => (
        // WHTEST-724：最近登录只展示时间，不再展示「刚刚受邀」等活动标签。
        <span>{formatLastLogin(user.lastLoginAt) || '—'}</span>
      ),
    },
    ...(hasActions
      ? [
          {
            title: copy.colActions,
            key: 'actions',
            width: 300,
            align: 'center' as const,
            onHeaderCell: () => ({ className: 'ump-col-actions' }),
            render: (_: unknown, user: UserRecord) => {
              const isSelf = Boolean(currentUserId && user.id === currentUserId);
              // 编辑 / 启停 / 重置密码随 user.edit，删除随 user.delete。
              const actionItems: UserActionItem[] = [];
              if (canEdit) {
                actionItems.push(
                  {
                    key: 'edit',
                    label: copy.edit,
                    onClick: () => onEdit(user),
                  },
                  {
                    key: 'toggle-status',
                    label: user.status === 'disabled' ? copy.enable : copy.disable,
                    disabled: isSelf && user.status !== 'disabled',
                    title: isSelf && user.status !== 'disabled' ? copy.selfDisableTitle : undefined,
                    onClick: () => onToggleStatus(user),
                  },
                  {
                    key: 'reset-password',
                    label: copy.resetPassword,
                    onClick: () => onResetPassword(user),
                  },
                );
              }
              if (canDelete) {
                actionItems.push({
                  key: 'delete',
                  label: copy.delete,
                  danger: true,
                  disabled: isSelf,
                  title: isSelf ? copy.selfDeleteTitle : undefined,
                  onClick: () => onDelete(user),
                });
              }
              return (
                <div className="ump-row-actions">
                  {actionItems.map((item) => (
                    <Button
                      key={item.key}
                      className={item.danger ? 'ump-danger-action' : undefined}
                      danger={item.danger === true}
                      disabled={item.disabled === true}
                      title={item.title}
                      onClick={item.onClick}
                      variant="text"
                      color={item.danger ? 'danger' : 'default'}
                    >
                      {item.label}
                    </Button>
                  ))}
                </div>
              );
            },
          },
        ]
      : []),
  ];

  const emptyContent =
    error && users.length === 0 ? (
      <div className="empty" role="alert">
        <div className="empty-title">{copy.loadFailed}</div>
        <div className="empty-desc">{error.message}</div>
        <Button className="btn btn-sm" htmlType="button" onClick={onRetry} size="small">
          {copy.retry}
        </Button>
      </div>
    ) : (
      <EmptyData
        variant="plain"
        title={hasFilters ? copy.emptyFilteredTitle : copy.emptyTitle}
        description={hasFilters ? copy.emptyFilteredDesc : copy.emptyDesc}
      >
        {hasFilters ? (
          <Button className="btn btn-sm" htmlType="button" onClick={onResetFilters} size="small">
            {copy.clearFilters}
          </Button>
        ) : null}
      </EmptyData>
    );

  return (
    <div className="ump-table-scroll page-panel">
      <Table<UserRecord>
        className="ump-table"
        rowKey="id"
        size="middle"
        columns={columns}
        dataSource={users}
        loading={loading}
        pagination={false}
        locale={{ emptyText: emptyContent }}
        scroll={{ x: 1400, y: '100%' }}
        tableLayout="fixed"
        onChange={handleTableChange}
      />
    </div>
  );
}
