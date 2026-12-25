import { useEffect, useId, useMemo, useState } from 'react';
import { UserAvatar, useTheme, type Language } from '../../../../host';
import { orgOptionLabel, orgTreeOptions } from './orgTreeOptions';
import { builtinOrgName, builtinRoleName } from '../orgs/builtinIdentityLabels';
import { decideEditSaveAction } from './EditUserDialog.saveAction';
import { UserConfirmDialog, UserDialog } from './UserDialogs';
import {
  deleteUser,
  describeError,
  resetUserPassword,
  updateUser,
  type OrganizationRecord,
  type RoleRecord,
  type UserRecord,
  type UserUpdateInput,
} from './usersApi';
import { Button, Form, Input, Select } from 'antd';


const EDIT_COPY: Record<
  Language,
  {
    title: string;
    unnamed: string;
    unassigned: string;
    nameLabel: string;
    roleLabel: string;
    orgLabel: string;
    statusLabel: string;
    statusActive: string;
    statusDisabled: string;
    securityLabel: string;
    customPasswordPlaceholder: string;
    weakPassword: string;
    resetPasswordBtn: string;
    passwordUpdatedNotice: string;
    tempPasswordNotice: string;
    deleteBtn: string;
    cancel: string;
    save: string;
    saving: string;
    disabledSuccess: string;
    savedSuccess: string;
    deletedSuccess: string;
    confirmResetTitle: string;
    confirmResetDesc: (email: string, hasCustom: boolean) => string;
    confirmResetBtn: string;
    confirmDisableTitle: string;
    confirmDisableDesc: (name: string) => string;
    confirmDisableBtn: string;
    confirmDeleteTitle: string;
    confirmDeleteDesc: (name: string, email: string) => string;
    confirmDeleteBtn: string;
  }
> = {
  zh: {
    title: '编辑成员',
    unnamed: '未命名成员',
    unassigned: '未分配',
    nameLabel: '姓名',
    roleLabel: '角色',
    orgLabel: '所属组织',
    statusLabel: '账号状态',
    statusActive: '启用',
    statusDisabled: '停用',
    securityLabel: '密码与安全',
    customPasswordPlaceholder: '留空自动生成临时密码（至少 8 位）',
    weakPassword: '新密码至少需要 8 个字符。',
    resetPasswordBtn: '重置密码',
    passwordUpdatedNotice: '已重设该成员密码。',
    tempPasswordNotice: '已生成一次性临时密码：',
    deleteBtn: '删除成员',
    cancel: '取消',
    save: '保存',
    saving: '保存中…',
    disabledSuccess: '已停用该成员账号',
    savedSuccess: '成员信息已更新',
    deletedSuccess: '已删除成员账号',
    confirmResetTitle: '重置成员密码',
    confirmResetDesc: (email, hasCustom) =>
      hasCustom
        ? `确认将 ${email} 的密码重设为您指定的新密码吗？`
        : `将为 ${email} 生成一次性随机临时密码，原密码立即失效。`,
    confirmResetBtn: '确认重置',
    confirmDisableTitle: '停用成员',
    confirmDisableDesc: (name) => `停用后 ${name} 将无法登录，现有会话立即失效。`,
    confirmDisableBtn: '停用账号',
    confirmDeleteTitle: '删除成员',
    confirmDeleteDesc: (name, email) => `删除后 ${name}（${email}）将永久移除且无法恢复。`,
    confirmDeleteBtn: '确认删除',
  },
  en: {
    title: 'Edit Member',
    unnamed: 'Unnamed member',
    unassigned: 'Unassigned',
    nameLabel: 'Display Name',
    roleLabel: 'Role',
    orgLabel: 'Organization',
    statusLabel: 'Status',
    statusActive: 'Active',
    statusDisabled: 'Disabled',
    securityLabel: 'Security',
    customPasswordPlaceholder: 'Blank to auto-generate (min 8 chars)',
    weakPassword: 'New password must be at least 8 characters.',
    resetPasswordBtn: 'Reset Password',
    passwordUpdatedNotice: 'Password updated.',
    tempPasswordNotice: 'Temporary password:',
    deleteBtn: 'Delete',
    cancel: 'Cancel',
    save: 'Save',
    saving: 'Saving…',
    disabledSuccess: 'Member disabled',
    savedSuccess: 'Member updated',
    deletedSuccess: 'Member deleted',
    confirmResetTitle: 'Reset Member Password',
    confirmResetDesc: (email, hasCustom) =>
      hasCustom
        ? `Set the specified new password for ${email}?`
        : `Generate a one-time temporary password for ${email}? Existing password will stop working.`,
    confirmResetBtn: 'Reset Password',
    confirmDisableTitle: 'Disable Member',
    confirmDisableDesc: (name) => `${name} will be signed out immediately and blocked from signing in.`,
    confirmDisableBtn: 'Disable Account',
    confirmDeleteTitle: 'Delete Member',
    confirmDeleteDesc: (name, email) => `Permanently delete ${name} (${email})? This cannot be undone.`,
    confirmDeleteBtn: 'Delete Member',
  },
};

export interface EditUserDialogProps {
  user: UserRecord | null;
  /** 页脚「删除成员」按 user.delete 显隐（编辑弹窗本身经 user.edit 的行内「编辑」进入）。 */
  canDelete: boolean;
  currentUserId?: string;
  roles: RoleRecord[];
  organizations: OrganizationRecord[];
  onClose: () => void;
  onSaved: (user: UserRecord, message: string) => void;
  onDeleted: (userId: string, message: string) => void;
}

type PendingAction =
  | { kind: 'disable'; changes: UserUpdateInput }
  | { kind: 'reset'; customPassword?: string; profileChanges?: UserUpdateInput }
  | { kind: 'delete' }
  | null;

/** 编辑成员：角色 / 组织 / 状态 / 姓名、管理员重置密码与删除；头像只读展示（WHTEST-739 起不提供上传 / 修改）。 */
export function EditUserDialog({
  user,
  canDelete,
  currentUserId,
  roles,
  organizations: organizationItems,
  onClose,
  onSaved,
  onDeleted,
}: EditUserDialogProps) {
  const { language } = useTheme();
  const copy = EDIT_COPY[language];
  const formId = useId();
  const isSelf = Boolean(user && currentUserId && user.id === currentUserId);
  // WHTEST-748：所属组织按组织树层级排序展示；仍是完整列表（存量成员可能挂在停用组织下，不过滤）。
  const organizations = useMemo(() => orgTreeOptions(organizationItems), [organizationItems]);

  const [displayName, setDisplayName] = useState('');
  const [role, setRole] = useState('');
  const [orgName, setOrgName] = useState('');
  const [status, setStatus] = useState<'active' | 'disabled'>('active');
  const [resetPasswordInput, setResetPasswordInput] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [tempPassword, setTempPassword] = useState<string | null>(null);
  const [pending, setPending] = useState<PendingAction>(null);
  const [pendingBusy, setPendingBusy] = useState(false);
  const [pendingError, setPendingError] = useState<string | null>(null);

  const userId = user?.id ?? null;

  useEffect(() => {
    if (!user) return;
    setDisplayName(user.displayName);
    setRole(user.role);
    setOrgName(user.orgName);
    setStatus(user.status);
    setResetPasswordInput('');
    setSaving(false);
    setError(null);
    setNotice(null);
    setTempPassword(null);
    setPending(null);
    setPendingBusy(false);
    setPendingError(null);
    // 仅在切换编辑目标成员时重置整个表单。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId]);

  const roleOptions = useMemo(() => {
    const options = roles.map((item) => ({ id: item.id, name: item.name }));
    if (user && !options.some((option) => option.id === user.role)) {
      options.unshift({ id: user.role, name: user.roleLabel || user.role });
    }
    return options;
  }, [roles, user]);

  const busy = saving;

  const applyChanges = async (changes: UserUpdateInput) => {
    if (!user) return;
    setSaving(true);
    setError(null);
    try {
      const updated = await updateUser(user.id, changes);
      onSaved(updated, changes.status === 'disabled' ? copy.disabledSuccess : copy.savedSuccess);
    } catch (err) {
      const msg = describeError(err, language).message;
      setError(msg);
      setPendingError(msg);
    } finally {
      setSaving(false);
      setPendingBusy(false);
    }
  };

  const submit = () => {
    if (!user) return;
    // WHTEST-1104：填了新密码后点「保存」，密码必须连同资料改动一并生效（裁决见 saveAction 叶子模块）。
    const action = decideEditSaveAction(user, {
      displayName,
      role,
      orgName,
      status,
      password: resetPasswordInput,
    });
    if (action.kind === 'weakPassword') {
      setError(copy.weakPassword);
      return;
    }
    if (action.kind === 'reset') {
      setPending({
        kind: 'reset',
        customPassword: action.customPassword,
        profileChanges: action.profileChanges,
      });
      setPendingError(null);
      return;
    }
    if (action.kind === 'close') {
      onClose();
      return;
    }
    if (action.kind === 'disable') {
      setPending({ kind: 'disable', changes: action.changes });
      setPendingError(null);
      return;
    }
    void applyChanges(action.changes);
  };

  const triggerResetPassword = () => {
    const trimmed = resetPasswordInput.trim();
    if (trimmed && trimmed.length < 8) {
      setError(copy.weakPassword);
      return;
    }
    setError(null);
    setPendingError(null);
    setPending({ kind: 'reset', customPassword: trimmed || undefined });
  };

  const confirmPending = async () => {
    if (!pending || !user) return;
    setPendingError(null);
    if (pending.kind === 'disable') {
      setPendingBusy(true);
      await applyChanges(pending.changes);
      return;
    }
    setPendingBusy(true);
    if (pending.kind === 'delete') {
      try {
        await deleteUser(user.id);
        setPending(null);
        onDeleted(user.id, copy.deletedSuccess);
      } catch (err) {
        setPendingError(describeError(err, language).message);
      } finally {
        setPendingBusy(false);
      }
      return;
    }
    try {
      // 从「保存」进来的重置会带上资料改动：先落资料再重设密码，两者一起生效（WHTEST-1104）。
      const profileChanges = pending.profileChanges;
      const updated =
        profileChanges && Object.keys(profileChanges).length > 0
          ? await updateUser(user.id, profileChanges)
          : user;
      const result = await resetUserPassword(user.id, pending.customPassword);
      setPending(null);
      setResetPasswordInput('');
      if (profileChanges !== undefined) {
        // 保存按钮触发：资料与密码都已生效，关闭弹窗并刷新列表。
        onSaved(
          updated,
          profileChanges?.status === 'disabled' ? copy.disabledSuccess : copy.savedSuccess,
        );
      } else if (result.temporaryPassword) {
        setNotice(copy.tempPasswordNotice);
        setTempPassword(result.temporaryPassword);
      } else {
        setTempPassword(null);
        setNotice(copy.passwordUpdatedNotice);
      }
    } catch (err) {
      setPendingError(describeError(err, language).message);
    } finally {
      setPendingBusy(false);
    }
  };

  const closePending = () => {
    if (pendingBusy) return;
    setPending(null);
    setPendingError(null);
  };

  const confirmTitle =
    pending?.kind === 'reset'
      ? copy.confirmResetTitle
      : pending?.kind === 'delete'
        ? copy.confirmDeleteTitle
        : copy.confirmDisableTitle;
  const confirmDescription =
    pending?.kind === 'reset'
      ? copy.confirmResetDesc(user?.email || '', Boolean(pending.customPassword))
      : pending?.kind === 'delete'
        ? copy.confirmDeleteDesc(user?.displayName || copy.unnamed, user?.email || '')
        : copy.confirmDisableDesc(user?.displayName || copy.unnamed);
  const confirmLabel =
    pending?.kind === 'reset'
      ? copy.confirmResetBtn
      : pending?.kind === 'delete'
        ? copy.confirmDeleteBtn
        : copy.confirmDisableBtn;

  return (
    <>
      <UserDialog
        open={Boolean(user)}
        title={copy.title}
        busy={saving}
        onClose={busy ? () => undefined : onClose}
        footer={
          <div className="ump-footer-split">
            {canDelete ? (
              <Button
                className="btn btn-danger"
                htmlType="button"
                onClick={() => {
                  setPendingError(null);
                  setPending({ kind: 'delete' });
                }}
                disabled={busy || isSelf}
                danger
              >
                {copy.deleteBtn}
              </Button>
            ) : null}
            <div className="ump-footer-right">
              <Button className="btn" htmlType="button" onClick={onClose} disabled={busy}>
                {copy.cancel}
              </Button>
              <Button className="btn btn-primary" htmlType="submit" form={formId} disabled={busy} type="primary">
                {saving ? copy.saving : copy.save}
              </Button>
            </div>
          </div>
        }
      >
        {user ? (
          <>
            <div className="ump-edit-meta">
              <UserAvatar
                avatarUrl={user.avatarUrl}
                avatarSeed={user.avatarSeed}
                userId={user.id}
                displayName={displayName || user.displayName}
                email={user.email}
                role={user.roleLabel || user.role}
                size="xl"
              />
              <div className="ump-edit-meta-body">
                <span className="ump-user-copy">
                  <span className="ump-user-name">{displayName.trim() || user.displayName || copy.unnamed}</span>
                  <span className="ump-user-mail">{user.email}</span>
                </span>
              </div>
            </div>
            <Form id={formId} className="form-grid ump-edit-grid" noValidate onFinish={submit}>
              <div className="field col-span-2">
                <label className="field-label" htmlFor="ump-edit-name">
                  {copy.nameLabel}
                </label>
                <Input
                  className="input"
                  id="ump-edit-name"
                  type="text"
                  value={displayName}
                  onChange={(event) => setDisplayName(event.target.value)}
                  disabled={saving}
                />
              </div>
              <div className="field">
                <label className="field-label" htmlFor="ump-edit-role">
                  {copy.roleLabel}
                </label>
                  <Select
                    className="select"
                    id="ump-edit-role"
                    value={role}
                    onChange={(value) => setRole(value)}
                    disabled={saving}
                  >
                    {roleOptions.map((option) => (
                      <Select.Option key={option.id} value={option.id}>
                        {builtinRoleName(option.id, option.name, language)}
                      </Select.Option>
                    ))}
                  </Select>
              </div>
              <div className="field">
                <label className="field-label" htmlFor="ump-edit-org">
                  {copy.orgLabel}
                </label>
                  <Select
                    className="select"
                    id="ump-edit-org"
                    value={orgName}
                    onChange={(value) => setOrgName(value)}
                    disabled={saving}
                  >
                    <Select.Option value="">{copy.unassigned}</Select.Option>
                    {orgName && !organizations.some((item) => item.org.name === orgName) ? (
                      <Select.Option value={orgName}>{orgName}</Select.Option>
                    ) : null}
                    {organizations.map((item) => (
                      <Select.Option key={item.org.id} value={item.org.name}>
                        {orgOptionLabel(item, builtinOrgName(item.org.name, language))}
                      </Select.Option>
                    ))}
                  </Select>
              </div>
              <div className="field">
                <label className="field-label" htmlFor="ump-edit-status">
                  {copy.statusLabel}
                </label>
                  <Select
                    className="select"
                    id="ump-edit-status"
                    value={status}
                    onChange={(value) => setStatus(value as 'active' | 'disabled')}
                    disabled={saving || isSelf}
                  >
                    <Select.Option value="active">{copy.statusActive}</Select.Option>
                    <Select.Option value="disabled">{copy.statusDisabled}</Select.Option>
                  </Select>
              </div>
              <div className="field col-span-2 ump-edit-reset">
                <label className="field-label" htmlFor="ump-edit-reset-password">
                  {copy.securityLabel}
                </label>
                <div className="ump-actions-inline">
                  <Input.Password
                    className="input"
                    id="ump-edit-reset-password"

                    autoComplete="new-password"
                    placeholder={copy.customPasswordPlaceholder}
                    value={resetPasswordInput}
                    onChange={(event) => setResetPasswordInput(event.target.value)}
                    disabled={saving}
                    style={{ flex: '1 1 200px' }}
                  />
                  <Button
                    className="btn btn-sm"
                    htmlType="button"
                    onClick={triggerResetPassword}
                    disabled={saving}
                   size="small">
                    {copy.resetPasswordBtn}
                  </Button>
                </div>
              </div>
            </Form>
            {notice ? (
              <div className="callout ump-dialog-alert" role="status">
                <span>
                  {notice}
                  {tempPassword ? <code className="ump-temp-code">{tempPassword}</code> : null}
                </span>
              </div>
            ) : null}
            {error ? (
              <div className="callout callout--danger ump-dialog-alert" role="alert">
                <span>{error}</span>
              </div>
            ) : null}
          </>
        ) : null}
      </UserDialog>

      <UserConfirmDialog
        open={pending !== null}
        title={confirmTitle}
        description={confirmDescription}
        confirmLabel={confirmLabel}
        tone={pending?.kind === 'disable' || pending?.kind === 'delete' ? 'danger' : 'primary'}
        busy={pendingBusy}
        error={pendingError}
        onConfirm={() => void confirmPending()}
        onClose={closePending}
      />
    </>
  );
}
