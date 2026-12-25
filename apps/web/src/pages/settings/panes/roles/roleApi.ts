import { api, ApiError } from '../../../../lib/api';
import type { Language } from '../../../../host';
import type {
  PermissionMatrixResponse,
  RoleAdminData,
  RoleCreatePayload,
  RoleListResponse,
  RoleRecord,
  RoleUpdatePayload,
} from './types';

/** 角色权限页的唯一数据入口，所有请求都经过 lib/api 的 token / 401 兜底。 */
export async function fetchRoleAdminData(): Promise<RoleAdminData> {
  const [roles, matrix] = await Promise.all([
    api.request<RoleListResponse>('/api/v1/roles'),
    api.request<PermissionMatrixResponse>('/api/v1/permissions/matrix'),
  ]);
  return {
    roles: roles.items,
    permissions: matrix.permissions,
  };
}

export function createRole(payload: RoleCreatePayload): Promise<RoleRecord> {
  return api.request<RoleRecord>('/api/v1/roles', { method: 'POST', json: payload });
}

export function updateRole(roleId: string, payload: RoleUpdatePayload): Promise<RoleRecord> {
  return api.request<RoleRecord>(`/api/v1/roles/${encodeURIComponent(roleId)}`, {
    method: 'PUT',
    json: payload,
  });
}

export function deleteRole(roleId: string): Promise<{ ok: boolean; deletedRoleId: string }> {
  return api.request<{ ok: boolean; deletedRoleId: string }>(
    `/api/v1/roles/${encodeURIComponent(roleId)}`,
    { method: 'DELETE' },
  );
}

const ROLE_ERROR_COPY: Record<
  Language,
  {
    codes: Record<string, string>;
    s403: string;
    s401: string;
    httpFallback: (status: number) => string;
    network: string;
    fallback: string;
  }
> = {
  zh: {
    codes: {
      permission_denied: '当前账号无权执行该角色操作，请联系平台管理员。',
      role_in_use: '仍有成员绑定该角色，请先调整成员角色后再删除。',
      conflict: '角色编码已存在，请更换编码后重试。',
      builtin_role_immutable: '系统管理员角色不可删除。',
      builtin_admin_immutable: '平台管理员必须保留全部权限。',
      role_not_found: '角色已不存在，请刷新后重试。',
    },
    s403: '当前账号无权访问或管理角色，请联系平台管理员。',
    s401: '登录已过期，请重新登录。',
    httpFallback: (status) => `请求失败（HTTP ${status}），请稍后重试。`,
    network: '网络连接失败，请检查后端服务是否可用。',
    fallback: '操作失败，请稍后重试。',
  },
  en: {
    codes: {
      permission_denied: 'Permission denied. Contact a platform administrator.',
      role_in_use: 'This role is still assigned to members. Reassign them before deleting.',
      conflict: 'Role code already exists.',
      builtin_role_immutable: 'System administrator role cannot be deleted.',
      builtin_admin_immutable: 'Platform Administrator must retain all permissions.',
      role_not_found: 'Role not found. Refresh and try again.',
    },
    s403: 'You do not have permission to view or manage roles.',
    s401: 'Session expired. Please sign in again.',
    httpFallback: (status) => `Request failed (HTTP ${status}). Please try again later.`,
    network: 'Network error. Check that the backend service is reachable.',
    fallback: 'Operation failed. Please try again later.',
  },
};

/** 把接口错误映射为可读双语文案，优先按后端稳定 error.code 匹配。 */
export function describeRoleError(error: unknown, language: Language = 'zh'): string {
  const copy = ROLE_ERROR_COPY[language];
  if (error instanceof ApiError) {
    if (error.code && copy.codes[error.code]) return copy.codes[error.code];
    if (error.status === 403) return copy.s403;
    if (error.status === 401) return copy.s401;
    if (error.message && error.message !== `HTTP ${error.status}`) return error.message;
    return copy.httpFallback(error.status);
  }
  if (error instanceof TypeError) return copy.network;
  if (error instanceof Error && error.message) return error.message;
  return copy.fallback;
}
