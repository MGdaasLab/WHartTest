import { useCallback, useState } from "react";
import {
  CAP,
  Slot,
  ToastHost,
  holds,
  useAuth,
  useComposition,
  useTheme,
  useToasts,
  type Language,
} from "../../../../host";
import {
  deleteUser,
  downloadUsersCsv,
  describeError,
  resetUserPassword,
  updateUser,
  type InvitedUserRecord,
  type UserRecord,
} from "./usersApi";
import { useUserDirectory, type StatusFilter } from "./useUserDirectory";
import { builtinOrgName, builtinRoleName } from "../orgs/builtinIdentityLabels";
import { UserConfirmDialog } from "./UserDialogs";
import { UserTable } from "./UserTable";
import { InviteUserDialog } from "./InviteUserDialog";
import { EditUserDialog } from "./EditUserDialog";
import "./userManagement.css";
import { Button, Input, Select } from "antd";
import { AppPagination, DEFAULT_PAGE_SIZE } from "../../../../components";
import { Download, RefreshCcw, UserPlus, Search } from "lucide-react";

interface Feedback {
  tone: "success" | "danger";
  text: string;
  tempPassword?: string;
}

type RowAction =
  | { kind: "status"; user: UserRecord; nextStatus: "active" | "disabled" }
  | { kind: "reset"; user: UserRecord }
  | { kind: "delete"; user: UserRecord }
  | null;

const USERS_COPY: Record<
  Language,
  {
    title: string;
    exporting: string;
    exportBtn: string;
    inviteBtn: string;
    retry: string;
    searchPlaceholder: string;
    searchAria: string;
    roleAria: string;
    allRoles: string;
    orgAria: string;
    allOrgs: string;
    statusAria: string;
    allStatus: string;
    statusActive: string;
    statusDisabled: string;
    clearFilters: string;
    refreshing: string;
    refresh: string;
    memberTotal: (total: number) => string;
    paginationTotal: (from: number, to: number, total: number) => string;
    exported: (filename: string) => string;
    invited: (name: string) => string;
    tempPasswordPrefix: string;
    dismiss: string;
    statusUpdated: (nextStatus: "active" | "disabled", name: string) => string;
    passwordReset: (name: string) => string;
    userDeleted: (name: string) => string;
    confirmDisableTitle: string;
    confirmEnableTitle: string;
    confirmDisableDesc: (name: string) => string;
    confirmEnableDesc: (name: string) => string;
    confirmDisableBtn: string;
    confirmEnableBtn: string;
    confirmResetTitle: string;
    confirmResetDesc: (email: string) => string;
    confirmResetBtn: string;
    confirmDeleteTitle: string;
    confirmDeleteDesc: (name: string, email: string) => string;
    confirmDeleteBtn: string;
  }
> = {
  zh: {
    title: "用户管理",
    exporting: "导出中…",
    exportBtn: "导出",
    inviteBtn: "新建用户",
    retry: "重试",
    searchPlaceholder: "搜索姓名或邮箱",
    searchAria: "搜索成员",
    roleAria: "按角色筛选",
    allRoles: "全部角色",
    orgAria: "按组织筛选",
    allOrgs: "全部组织",
    statusAria: "按状态筛选",
    allStatus: "全部状态",
    statusActive: "启用",
    statusDisabled: "已停用",
    clearFilters: "清除",
    refreshing: "刷新中…",
    refresh: "刷新",
    memberTotal: (total) => `共 ${total} 位成员`,
    paginationTotal: (from, to, total) =>
      `第 ${from}-${to} 条 / 共 ${total} 条`,
    exported: (filename) => `已导出成员列表（${filename}）`,
    invited: (name) => `已创建成员 ${name}`,
    tempPasswordPrefix: "临时密码：",
    dismiss: "关闭提示",
    statusUpdated: (nextStatus, name) =>
      nextStatus === "disabled" ? `已停用成员 ${name}` : `已启用成员 ${name}`,
    passwordReset: (name) => `已重置 ${name} 的密码`,
    userDeleted: (name) => `已删除成员 ${name}`,
    confirmDisableTitle: "停用成员",
    confirmEnableTitle: "启用成员",
    confirmDisableDesc: (name) =>
      `停用后 ${name} 将立即下线并无法登录，可随时重新启用。`,
    confirmEnableDesc: (name) => `启用后将恢复 ${name} 的登录与平台访问权限。`,
    confirmDisableBtn: "停用账号",
    confirmEnableBtn: "启用账号",
    confirmResetTitle: "重置成员密码",
    confirmResetDesc: (email) =>
      `将为 ${email} 生成一次性随机临时密码，原密码立即失效。`,
    confirmResetBtn: "确认重置",
    confirmDeleteTitle: "删除成员",
    confirmDeleteDesc: (name, email) =>
      `确认永久删除 ${name}（${email}）吗？此操作无法撤销。`,
    confirmDeleteBtn: "确认删除",
  },
  en: {
    title: "Users",
    exporting: "Exporting…",
    exportBtn: "Export",
    inviteBtn: "New User",
    retry: "Retry",
    searchPlaceholder: "Search name or email",
    searchAria: "Search members",
    roleAria: "Filter by role",
    allRoles: "All Roles",
    orgAria: "Filter by organization",
    allOrgs: "All Organizations",
    statusAria: "Filter by status",
    allStatus: "All Statuses",
    statusActive: "Active",
    statusDisabled: "Disabled",
    clearFilters: "Clear",
    refreshing: "Refreshing…",
    refresh: "Refresh",
    memberTotal: (total) => `${total} members in total`,
    paginationTotal: (from, to, total) => `${from}-${to} of ${total} members`,
    exported: (filename) => `Exported member list (${filename})`,
    invited: (name) => `Created member ${name}`,
    tempPasswordPrefix: "Temporary password:",
    dismiss: "Dismiss",
    statusUpdated: (nextStatus, name) =>
      nextStatus === "disabled"
        ? `Disabled user ${name}`
        : `Enabled user ${name}`,
    passwordReset: (name) => `Reset password for ${name}`,
    userDeleted: (name) => `Deleted user ${name}`,
    confirmDisableTitle: "Disable Member",
    confirmEnableTitle: "Enable Member",
    confirmDisableDesc: (name) =>
      `${name} will be signed out immediately and blocked from signing in.`,
    confirmEnableDesc: (name) => `Restore sign-in access for ${name}?`,
    confirmDisableBtn: "Disable Account",
    confirmEnableBtn: "Enable Account",
    confirmResetTitle: "Reset Password",
    confirmResetDesc: (email) =>
      `Generate a new one-time temporary password for ${email}? The existing password will stop working.`,
    confirmResetBtn: "Reset Password",
    confirmDeleteTitle: "Delete Member",
    confirmDeleteDesc: (name, email) =>
      `Permanently delete ${name} (${email})? This cannot be undone.`,
    confirmDeleteBtn: "Delete Member",
  },
};

/**
 * 用户与成员（设置 · settings-users）。
 * 数据全部来自 /api/v1/users 等真实接口；写操作由后端权限裁决，前端只做可读反馈。
 */
export function UserManagementPane() {
  const { language } = useTheme();
  const copy = USERS_COPY[language];
  const { user: authUser, refreshSession } = useAuth();
  const directory = useUserDirectory();
  const { can } = useComposition();
  // 写入口各按操作级点显隐（docs/PERMISSION-ACTIONS.md §2「用户管理」）：新建 = user.create，
  // 编辑 / 启停 / 重置密码 = user.edit，导出 = user.export，删除 = user.delete。
  const canCreate = holds(can, CAP.user.create);
  const canEdit = holds(can, CAP.user.edit);
  const canExport = holds(can, CAP.user.export);
  const canDelete = holds(can, CAP.user.delete);
  const [inviteOpen, setInviteOpen] = useState(false);
  const [editing, setEditing] = useState<UserRecord | null>(null);
  const [rowAction, setRowAction] = useState<RowAction>(null);
  const [rowBusy, setRowBusy] = useState(false);
  const [rowError, setRowError] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const { items: toasts, push: pushToast, dismiss: dismissToast } = useToasts();
  // 临时密码是需复制的凭据，必须常驻页内直到手动关闭；其余瞬时反馈走气泡 Toast。
  const [feedback, setFeedback] = useState<Feedback | null>(null);

  const notify = useCallback(
    (tone: Feedback["tone"], text: string, tempPassword?: string) => {
      if (tempPassword) {
        setFeedback({ tone, text, tempPassword });
      } else {
        pushToast(text, tone);
      }
    },
    [pushToast],
  );

  const { page, roles, organizations, filters, loading, refreshing, error } =
    directory;

  const handleExport = async () => {
    setExporting(true);
    try {
      const filename = await downloadUsersCsv(language);
      notify("success", copy.exported(filename));
    } catch (err) {
      notify("danger", describeError(err, language).message);
    } finally {
      setExporting(false);
    }
  };

  const confirmRowAction = async () => {
    if (!rowAction) return;
    setRowBusy(true);
    setRowError(null);
    const label = rowAction.user.displayName || rowAction.user.email;
    try {
      if (rowAction.kind === "status") {
        await updateUser(rowAction.user.id, { status: rowAction.nextStatus });
        setRowAction(null);
        notify("success", copy.statusUpdated(rowAction.nextStatus, label));
        directory.reload();
      } else if (rowAction.kind === "reset") {
        const res = await resetUserPassword(rowAction.user.id);
        setRowAction(null);
        notify(
          "success",
          copy.passwordReset(label),
          res.temporaryPassword || undefined,
        );
      } else {
        await deleteUser(rowAction.user.id);
        setRowAction(null);
        notify("success", copy.userDeleted(label));
        directory.reload();
      }
    } catch (err) {
      setRowError(describeError(err, language).message);
    } finally {
      setRowBusy(false);
    }
  };

  const rowConfirmMeta = (() => {
    if (!rowAction) return null;
    const label = rowAction.user.displayName || rowAction.user.email;
    if (rowAction.kind === "status") {
      const disabling = rowAction.nextStatus === "disabled";
      return {
        title: disabling ? copy.confirmDisableTitle : copy.confirmEnableTitle,
        description: disabling
          ? copy.confirmDisableDesc(label)
          : copy.confirmEnableDesc(label),
        confirmLabel: disabling
          ? copy.confirmDisableBtn
          : copy.confirmEnableBtn,
        tone: disabling ? ("danger" as const) : ("primary" as const),
      };
    }
    if (rowAction.kind === "reset") {
      return {
        title: copy.confirmResetTitle,
        description: copy.confirmResetDesc(rowAction.user.email),
        confirmLabel: copy.confirmResetBtn,
        tone: "primary" as const,
      };
    }
    return {
      title: copy.confirmDeleteTitle,
      description: copy.confirmDeleteDesc(label, rowAction.user.email),
      confirmLabel: copy.confirmDeleteBtn,
      tone: "danger" as const,
    };
  })();

  return (
    <div className="page page--fixed ump" data-page="settings-users">
      <header className="page-head">
        <h1 className="page-title">{copy.title}</h1>
        <div className="page-actions">
          <Button onClick={directory.reload} disabled={refreshing}>
            <RefreshCcw size={15} />
            {refreshing ? copy.refreshing : copy.refresh}
          </Button>
          {canExport ? (
            <Button onClick={() => void handleExport()} disabled={exporting}>
              <Download size={15} />
              {exporting ? copy.exporting : copy.exportBtn}
            </Button>
          ) : null}
          {canCreate ? (
            <Button onClick={() => setInviteOpen(true)} type="primary">
              <UserPlus size={15} />
              {copy.inviteBtn}
            </Button>
          ) : null}
        </div>
      </header>

      {feedback ? (
        <div
          className={
            feedback.tone === "danger"
              ? "callout callout--danger ump-feedback"
              : "callout ump-feedback"
          }
          role="status"
        >
          <span>
            {feedback.text}
            {feedback.tempPassword ? (
              <>
                {" "}
                {copy.tempPasswordPrefix}
                <code className="ump-temp-code">{feedback.tempPassword}</code>
              </>
            ) : null}
          </span>
          {feedback.tempPassword ? (
            <Button
              className="btn btn-sm btn-ghost"
              htmlType="button"
              aria-label={copy.dismiss}
              onClick={() => setFeedback(null)}
              type="text"
              size="small"
            >
              ×
            </Button>
          ) : null}
        </div>
      ) : null}

      {error && page.items.length > 0 ? (
        <div className="callout callout--danger ump-feedback" role="alert">
          <span>{error.message}</span>
          <Button
            className="btn btn-sm btn-ghost"
            htmlType="button"
            onClick={directory.reload}
            type="text"
            size="small"
          >
            {copy.retry}
          </Button>
        </div>
      ) : null}

      <div className="panel page-panel ump-panel">
        <div className="search-toolbar">
          <div className="search-box">
            <Input
              className="input"
              prefix={<Search style={{ color: "var(--text-ph)" }} size={15} />}
              value={filters.keyword}
              placeholder={copy.searchPlaceholder}
              aria-label={copy.searchAria}
              onChange={(event) => directory.setKeyword(event.target.value)}
            />
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={copy.roleAria}
                value={filters.role}
                onChange={(value) => directory.setRole(value)}
              >
                <Select.Option value="">{copy.allRoles}</Select.Option>
                {roles.map((role) => (
                  <Select.Option key={role.id} value={role.id}>
                    {builtinRoleName(role.id, role.name, language)}
                  </Select.Option>
                ))}
              </Select>
            </div>
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={copy.orgAria}
                value={filters.org}
                onChange={(value) => directory.setOrg(value)}
              >
                <Select.Option value="">{copy.allOrgs}</Select.Option>
                {organizations.map((org) => (
                  <Select.Option key={org.id} value={org.name}>
                    {builtinOrgName(org.name, language)}
                  </Select.Option>
                ))}
              </Select>
            </div>
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={copy.statusAria}
                value={filters.status}
                onChange={(value) => directory.setStatus(value as StatusFilter)}
              >
                <Select.Option value="">{copy.allStatus}</Select.Option>
                <Select.Option value="active">
                  {copy.statusActive}
                </Select.Option>
                <Select.Option value="disabled">
                  {copy.statusDisabled}
                </Select.Option>
              </Select>
            </div>
          </div>
          <div className="actions">
            {/* <span className="tips">{copy.memberTotal(page.total)}</span> */}
            {directory.hasFilters ? (
              <Button onClick={directory.resetFilters} type="primary">
                {copy.clearFilters}
              </Button>
            ) : null}
          </div>
        </div>

        <UserTable
          users={page.items}
          loading={loading}
          error={error}
          hasFilters={directory.hasFilters}
          canEdit={canEdit}
          canDelete={canDelete}
          currentUserId={authUser?.id}
          sortBy={directory.sortBy}
          sortDir={directory.sortDir}
          onSortChange={directory.setSort}
          onRetry={directory.reload}
          onResetFilters={directory.resetFilters}
          onEdit={setEditing}
          onToggleStatus={(user) => {
            setRowError(null);
            setRowAction({
              kind: "status",
              user,
              nextStatus: user.status === "disabled" ? "active" : "disabled",
            });
          }}
          onResetPassword={(user) => {
            setRowError(null);
            setRowAction({ kind: "reset", user });
          }}
          onDelete={(user) => {
            setRowError(null);
            setRowAction({ kind: "delete", user });
          }}
        />

        {page.total > 0 ? (
          <AppPagination
            className="ump-pagination"
            size="small"
            current={directory.pageIndex}
            total={page.total}
            pageSize={page.pageSize || DEFAULT_PAGE_SIZE}
            disabled={refreshing}
            showSizeChanger={false}
            showTotal={(total, range) =>
              copy.paginationTotal(range[0], range[1], total)
            }
            onChange={(nextPage) => directory.goToPage(nextPage)}
          />
        ) : null}
      </div>

      <Slot id="settings.section" contextData={{ scope: "users" }} />

      <InviteUserDialog
        open={inviteOpen}
        roles={roles}
        organizations={organizations}
        onClose={() => setInviteOpen(false)}
        onInvited={(user: InvitedUserRecord) => {
          setInviteOpen(false);
          notify(
            "success",
            copy.invited(user.displayName || user.email),
            user.temporaryPassword || undefined,
          );
          directory.reload();
        }}
      />

      <EditUserDialog
        user={editing}
        canDelete={canDelete}
        currentUserId={authUser?.id}
        roles={roles}
        organizations={organizations}
        onClose={() => setEditing(null)}
        onSaved={(updated, message) => {
          setEditing(null);
          notify("success", message);
          directory.reload();
          if (authUser && updated.id === authUser.id) {
            void refreshSession();
          }
        }}
        onDeleted={(_userId, message) => {
          setEditing(null);
          notify("success", message);
          directory.reload();
        }}
      />

      <UserConfirmDialog
        open={rowAction !== null}
        title={rowConfirmMeta?.title ?? ""}
        description={rowConfirmMeta?.description ?? ""}
        confirmLabel={rowConfirmMeta?.confirmLabel ?? ""}
        tone={rowConfirmMeta?.tone ?? "primary"}
        busy={rowBusy}
        error={rowError}
        onConfirm={() => void confirmRowAction()}
        onClose={() => {
          if (rowBusy) return;
          setRowAction(null);
          setRowError(null);
        }}
      />

      <ToastHost items={toasts} onDismiss={dismissToast} />
    </div>
  );
}
