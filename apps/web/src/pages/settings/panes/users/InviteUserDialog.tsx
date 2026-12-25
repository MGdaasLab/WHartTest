import { useEffect, useId, useMemo, useState } from 'react';
import { useTheme, type Language } from '../../../../host';
import { selectableInviteOrganizations } from './InviteUserDialog.orgOptions';
import { orgOptionLabel, orgTreeOptions } from './orgTreeOptions';
import { builtinOrgName, builtinRoleName } from '../orgs/builtinIdentityLabels';
import { UserDialog } from './UserDialogs';
import {
  describeError,
  inviteUser,
  type InvitedUserRecord,
  type OrganizationRecord,
  type RoleRecord,
} from './usersApi';
import { Button, Form, Input, Select } from 'antd';


const INVITE_COPY: Record<
  Language,
  {
    title: string;
    cancel: string;
    sending: string;
    send: string;
    emailLabel: string;
    emailPlaceholder: string;
    invalidEmail: string;
    weakPassword: string;
    nameLabel: string;
    namePlaceholder: string;
    passwordLabel: string;
    passwordPlaceholder: string;
    roleLabel: string;
    noRolesOption: string;
    roleRequired: string;
    orgLabel: string;
    unassignedOrg: string;
  }
> = {
  zh: {
    title: '新建用户',
    cancel: '取消',
    sending: '创建中…',
    send: '创建用户',
    emailLabel: '邮箱地址',
    emailPlaceholder: 'name@company.com',
    invalidEmail: '请输入有效的邮箱地址。',
    weakPassword: '初始密码至少需要 8 个字符。',
    nameLabel: '姓名',
    namePlaceholder: '留空时使用邮箱前缀',
    passwordLabel: '初始密码（可选）',
    passwordPlaceholder: '留空自动生成临时密码',
    roleLabel: '角色',
    noRolesOption: '暂无角色，请先新建角色',
    roleRequired: '请选择角色。',
    orgLabel: '所属组织',
    unassignedOrg: '暂不分配',
  },
  en: {
    title: 'New User',
    cancel: 'Cancel',
    sending: 'Creating…',
    send: 'Create User',
    emailLabel: 'Email',
    emailPlaceholder: 'name@company.com',
    invalidEmail: 'Enter a valid email address.',
    weakPassword: 'Initial password must be at least 8 characters.',
    nameLabel: 'Display Name',
    namePlaceholder: 'Uses email prefix if blank',
    passwordLabel: 'Initial Password (Optional)',
    passwordPlaceholder: 'Leave blank to generate a temp password',
    roleLabel: 'Role',
    noRolesOption: 'No roles yet — create one first',
    roleRequired: 'Select a role.',
    orgLabel: 'Organization',
    unassignedOrg: 'Unassigned',
  },
};

export interface InviteUserDialogProps {
  open: boolean;
  roles: RoleRecord[];
  organizations: OrganizationRecord[];
  onClose: () => void;
  onInvited: (user: InvitedUserRecord) => void;
}

const EMAIL_PATTERN = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

/** 邀请成员：邮箱 + 姓名 + 可选初始密码 + 角色 + 组织。 */
export function InviteUserDialog({
  open,
  roles,
  organizations,
  onClose,
  onInvited,
}: InviteUserDialogProps) {
  const { language } = useTheme();
  const copy = INVITE_COPY[language];
  const formId = useId();
  const defaultRole = useMemo(() => roles[0]?.id || '', [roles]);
  // WHTEST-742：新建用户不展示已停用的组织（含上级被停用、自身仍「启用」的子组织）。
  // WHTEST-748：可选组织按组织树层级排序展示（先过滤再排树）。
  const orgOptions = useMemo(
    () => orgTreeOptions(selectableInviteOrganizations(organizations)),
    [organizations],
  );

  const [email, setEmail] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [initialPassword, setInitialPassword] = useState('');
  const [role, setRole] = useState(defaultRole);
  const [orgName, setOrgName] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setEmail('');
    setDisplayName('');
    setInitialPassword('');
    setRole(defaultRole);
    setOrgName('');
    setError(null);
    setSubmitting(false);
  }, [open, defaultRole]);

  const submit = async () => {
    const normalized = email.trim().toLowerCase();
    if (!EMAIL_PATTERN.test(normalized)) {
      setError(copy.invalidEmail);
      return;
    }
    const trimmedPassword = initialPassword.trim();
    if (trimmedPassword && trimmedPassword.length < 8) {
      setError(copy.weakPassword);
      return;
    }
    if (!role) {
      setError(copy.roleRequired);
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const created = await inviteUser({
        email: normalized,
        displayName: displayName.trim(),
        role,
        orgName,
        ...(trimmedPassword ? { initialPassword: trimmedPassword } : {}),
      });
      onInvited(created);
    } catch (err) {
      setError(describeError(err, language).message);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <UserDialog
      open={open}
      title={copy.title}
      busy={submitting}
      onClose={submitting ? () => undefined : onClose}
      footer={
        <>
          <Button className="btn" htmlType="button" onClick={onClose} disabled={submitting}>
            {copy.cancel}
          </Button>
          <Button className="btn btn-primary" htmlType="submit" form={formId} disabled={submitting} type="primary">
            {submitting ? copy.sending : copy.send}
          </Button>
        </>
      }
    >
      <Form id={formId} className="form-grid" noValidate onFinish={() => void submit()}>
        <div className="field col-span-2">
          <label className="field-label" htmlFor="ump-invite-email">
            {copy.emailLabel} <span className="req">*</span>
          </label>
          <Input
            className="input"
            id="ump-invite-email"
            type="email"
            autoComplete="off"
            placeholder={copy.emailPlaceholder}
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            disabled={submitting}
          />
        </div>
        <div className="field col-span-2">
          <label className="field-label" htmlFor="ump-invite-name">
            {copy.nameLabel}
          </label>
          <Input
            className="input"
            id="ump-invite-name"
            type="text"
            placeholder={copy.namePlaceholder}
            value={displayName}
            onChange={(event) => setDisplayName(event.target.value)}
            disabled={submitting}
          />
        </div>
        <div className="field col-span-2">
          <label className="field-label" htmlFor="ump-invite-password">
            {copy.passwordLabel}
          </label>
          <Input.Password
            className="input"
            id="ump-invite-password"

            autoComplete="new-password"
            placeholder={copy.passwordPlaceholder}
            value={initialPassword}
            onChange={(event) => setInitialPassword(event.target.value)}
            disabled={submitting}
          />
        </div>
        <div className="field">
          <label className="field-label" htmlFor="ump-invite-role">
            {copy.roleLabel}
          </label>
            <Select
              className="select"
              id="ump-invite-role"
              value={role}
              onChange={(value) => setRole(value)}
              disabled={submitting}
            >
              {roles.length === 0 ? (
                <Select.Option value="" disabled>
                  {copy.noRolesOption}
                </Select.Option>
              ) : null}
              {roles.map((item) => (
                <Select.Option key={item.id} value={item.id}>
                  {builtinRoleName(item.id, item.name, language)}
                </Select.Option>
              ))}
            </Select>
        </div>
        <div className="field">
          <label className="field-label" htmlFor="ump-invite-org">
            {copy.orgLabel}
          </label>
            <Select
              className="select"
              id="ump-invite-org"
              value={orgName}
              onChange={(value) => setOrgName(value)}
              disabled={submitting}
            >
              <Select.Option value="">{copy.unassignedOrg}</Select.Option>
              {orgOptions.map((item) => (
                <Select.Option key={item.org.id} value={item.org.name}>
                  {orgOptionLabel(item, builtinOrgName(item.org.name, language))}
                </Select.Option>
              ))}
            </Select>
        </div>
      </Form>
      {error ? (
        <div className="callout callout--danger ump-dialog-alert" role="alert">
          <span>{error}</span>
        </div>
      ) : null}
    </UserDialog>
  );
}
