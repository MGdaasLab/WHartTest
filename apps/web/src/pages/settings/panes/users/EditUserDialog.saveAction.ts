import type { UserUpdateInput } from './usersApi';

/** 编辑成员弹窗「保存」时的表单快照（与 EditUserDialog 的受控状态一一对应）。 */
export interface EditSaveUserSnapshot {
  displayName: string;
  role: string;
  orgName: string;
  status: 'active' | 'disabled';
}

export interface EditSaveForm extends EditSaveUserSnapshot {
  /** 「密码与安全」输入框的原始值（未 trim）。 */
  password: string;
}

/**
 * 「保存」按钮的动作裁决（WHTEST-1104）。
 *
 * 根因：保存只提交姓名/角色/组织/状态，「密码与安全」里填的新密码被静默丢弃，
 * 管理员点保存后改用新密码登录报「邮箱或密码错误」。修复：填了合法新密码时，保存必须
 * 连同资料改动一起走重置确认，确认后两者一并生效。弱密码先拦；其余沿用原有分支。
 */
export type EditSaveAction =
  | { kind: 'weakPassword' }
  | { kind: 'reset'; customPassword: string; profileChanges: UserUpdateInput }
  | { kind: 'close' }
  | { kind: 'disable'; changes: UserUpdateInput }
  | { kind: 'apply'; changes: UserUpdateInput };

export function buildEditUserChanges(
  user: EditSaveUserSnapshot,
  form: EditSaveUserSnapshot,
): UserUpdateInput {
  const changes: UserUpdateInput = {};
  const nextName = form.displayName.trim();
  if (nextName && nextName !== user.displayName) changes.displayName = nextName;
  if (form.role && form.role !== user.role) changes.role = form.role;
  if (form.orgName !== user.orgName) changes.orgName = form.orgName;
  if (form.status !== user.status) changes.status = form.status;
  return changes;
}

export function decideEditSaveAction(user: EditSaveUserSnapshot, form: EditSaveForm): EditSaveAction {
  const changes = buildEditUserChanges(user, form);
  const nextPassword = form.password.trim();
  if (nextPassword && nextPassword.length < 8) return { kind: 'weakPassword' };
  if (nextPassword) {
    return { kind: 'reset', customPassword: nextPassword, profileChanges: changes };
  }
  if (Object.keys(changes).length === 0) return { kind: 'close' };
  if (changes.status === 'disabled') return { kind: 'disable', changes };
  return { kind: 'apply', changes };
}
