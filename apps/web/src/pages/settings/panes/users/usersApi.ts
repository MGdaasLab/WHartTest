import { ApiError, api } from '../../../../lib/api';
import type { Language } from '../../../../host/ThemeProvider';
import type { TableSortDir } from '../../../../components/table';

/** 成员账号（对应 GET /api/v1/users 的 items[]）。 */
export interface UserRecord {
  id: string;
  tenantId: string;
  email: string;
  displayName: string;
  role: string;
  roleLabel: string;
  orgId: string;
  orgName: string;
  status: 'active' | 'disabled';
  presence: '在线' | '离线';
  lastActiveLabel: string;
  lastLoginAt: string;
  /** 账号创建时间（ISO 字符串；旧快照恢复的存量用户由后端回填基线时间）。 */
  createdAt: string;
  avatarUrl?: string | null;
  avatarSeed?: string;
}

export interface UsersSummary {
  totalMembers: number;
  adminCount: number;
  onlineCount: number;
}

export interface UsersPage {
  items: UserRecord[];
  total: number;
  page: number;
  pageSize: number;
  summary: UsersSummary;
}

export interface RoleRecord {
  id: string;
  code: string;
  name: string;
  roleType: string;
  dataScope: string;
  memberCount: number;
  /** 后端仍返回该字段，前端已不参与任何展示或过滤逻辑。 */
  assignable: boolean;
  description: string;
}

export interface RolesResponse {
  items: RoleRecord[];
  total: number;
  totalMembers: number;
}

export interface OrganizationRecord {
  id: string;
  code: string;
  name: string;
  description: string;
  leader: string;
  memberCount: number;
  parentId: string | null;
  isRoot: boolean;
  status: string;
  createdAt: string;
}

export interface OrganizationsResponse {
  items: OrganizationRecord[];
  total: number;
}

export type UserSortKey =
  | 'displayName'
  | 'role'
  | 'orgName'
  | 'status'
  | 'createdAt'
  | 'lastLoginAt';
export type UserSortDir = TableSortDir;

export interface UsersQuery {
  keyword: string;
  role: string;
  org: string;
  status: '' | 'active' | 'disabled';
  sortBy: UserSortKey;
  sortDir: UserSortDir;
  page: number;
  pageSize: number;
}

export interface InvitedUserRecord extends UserRecord {
  temporaryPassword?: string | null;
}

export interface PasswordResetResult {
  ok: boolean;
  userId: string;
  email: string;
  temporaryPassword?: string | null;
}

export interface UserInviteInput {
  email: string;
  displayName: string;
  role: string;
  orgName: string;
  initialPassword?: string;
}

export interface UserUpdateInput {
  displayName?: string;
  role?: string;
  orgName?: string;
  status?: 'active' | 'disabled';
}

function buildQuery(query: UsersQuery): string {
  const params = new URLSearchParams();
  if (query.keyword.trim()) params.set('keyword', query.keyword.trim());
  if (query.role) params.set('role', query.role);
  if (query.org) params.set('org', query.org);
  if (query.status) params.set('status', query.status);
  params.set('sort_by', query.sortBy);
  params.set('sort_dir', query.sortDir);
  params.set('page', String(query.page));
  params.set('page_size', String(query.pageSize));
  return params.toString();
}

export function fetchUsers(query: UsersQuery): Promise<UsersPage> {
  return api.request<UsersPage>(`/api/v1/users?${buildQuery(query)}`);
}

export function fetchRoles(): Promise<RolesResponse> {
  return api.request<RolesResponse>('/api/v1/roles');
}

export function fetchOrganizations(): Promise<OrganizationsResponse> {
  return api.request<OrganizationsResponse>('/api/v1/organizations');
}

export function inviteUser(input: UserInviteInput): Promise<InvitedUserRecord> {
  return api.request<InvitedUserRecord>('/api/v1/users/invite', { method: 'POST', json: input });
}

export function updateUser(userId: string, input: UserUpdateInput): Promise<UserRecord> {
  return api.request<UserRecord>(`/api/v1/users/${encodeURIComponent(userId)}`, {
    method: 'PUT',
    json: input,
  });
}

export function resetUserPassword(userId: string, newPassword?: string): Promise<PasswordResetResult> {
  return api.request<PasswordResetResult>(`/api/v1/users/${encodeURIComponent(userId)}/reset-password`, {
    method: 'POST',
    json: newPassword ? { newPassword } : {},
  });
}

export function deleteUser(userId: string): Promise<{ ok: boolean; deletedUserId: string }> {
  return api.request<{ ok: boolean; deletedUserId: string }>(`/api/v1/users/${encodeURIComponent(userId)}`, {
    method: 'DELETE',
  });
}

const USER_ERROR_COPY: Record<
  Language,
  {
    codes: Record<string, string>;
    status403: string;
    status404: string;
    status409: string;
    network: string;
    fallback: string;
    exportFailed: (status: number) => string;
  }
> = {
  zh: {
    codes: {
      permission_denied: '当前账号没有成员管理权限，请联系平台管理员。',
      conflict: '该邮箱已在成员列表中，无需重复邀请。',
      user_not_found: '成员不存在或已被移除，请刷新后重试。',
      last_admin_protected: '系统必须保留至少一名启用中的平台管理员。',
      cannot_delete_self: '不能删除当前正在登录的账号。',
      cannot_disable_self: '不能停用当前正在登录的账号。',
      weak_password: '密码长度至少为 8 位，请重新输入。',
      role_required: '请为新用户选择角色。',
      role_not_found: '所选角色不存在，请刷新后重试。',
      org_not_found: '所选组织不存在，请刷新后重试。',
    },
    status403: '当前账号没有成员管理权限，请联系平台管理员。',
    status404: '成员不存在或已被移除，请刷新后重试。',
    status409: '该邮箱已在成员列表中，无需重复邀请。',
    network: '网络异常，请检查连接后重试。',
    fallback: '请求失败，请稍后重试。',
    exportFailed: (status) => `导出失败（HTTP ${status}）`,
  },
  en: {
    codes: {
      permission_denied: 'You do not have permission to manage members.',
      conflict: 'A member with this email already exists.',
      user_not_found: 'Member not found or already removed.',
      last_admin_protected: 'At least one active platform administrator is required.',
      cannot_delete_self: 'You cannot delete the currently signed-in account.',
      cannot_disable_self: 'You cannot disable the currently signed-in account.',
      weak_password: 'Password must be at least 8 characters long.',
      role_required: 'Select a role for the new user.',
      role_not_found: 'Selected role not found. Refresh and try again.',
      org_not_found: 'Selected organization not found. Refresh and try again.',
    },
    status403: 'You do not have permission to manage members.',
    status404: 'Member not found or already removed.',
    status409: 'A member with this email already exists.',
    network: 'Network error. Check your connection and try again.',
    fallback: 'Request failed. Please try again later.',
    exportFailed: (status) => `Export failed (HTTP ${status})`,
  },
};

/** 导出成员 CSV：直接取原始响应，按后端 Content-Disposition 的文件名落盘。 */
export async function downloadUsersCsv(language: Language = 'zh'): Promise<string> {
  const response = await api.fetch('/api/v1/users/export', { headers: { Accept: 'text/csv' } });
  if (!response.ok) {
    throw new ApiError(USER_ERROR_COPY[language].exportFailed(response.status), response.status, undefined);
  }
  const blob = await response.blob();
  const disposition = response.headers.get('content-disposition') || '';
  const matched = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = matched?.[1] || 'wharttest-users.csv';
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
  return filename;
}

export interface ReadableError {
  status: number;
  message: string;
}

/** 把接口错误映射为本地双语文案，优先按后端稳定 error.code 匹配。 */
export function describeError(error: unknown, language: Language = 'zh'): ReadableError {
  const copy = USER_ERROR_COPY[language];
  if (error instanceof ApiError) {
    if (error.code && copy.codes[error.code]) {
      return { status: error.status, message: copy.codes[error.code] };
    }
    if (error.status === 403) {
      return { status: 403, message: copy.status403 };
    }
    if (error.status === 409) {
      return { status: 409, message: copy.status409 };
    }
    if (error.status === 404) {
      return { status: 404, message: copy.status404 };
    }
    return { status: error.status, message: error.message || copy.fallback };
  }
  if (error instanceof TypeError) {
    return { status: 0, message: copy.network };
  }
  const message = error instanceof Error ? error.message : copy.fallback;
  return { status: 0, message };
}

/** 最近登录时间：ISO → 本地「MM-DD HH:mm」，缺失时返回空串。 */
export function formatLastLogin(iso: string): string {
  if (!iso) return '';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  const pad = (value: number) => String(value).padStart(2, '0');
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
