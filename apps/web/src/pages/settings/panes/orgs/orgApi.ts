import { ApiError, api } from '../../../../lib/api';
import type { Language } from '../../../../host/ThemeProvider';

/** 组织状态（后端 Literal["启用", "停用"]）。 */
export type OrgStatus = '启用' | '停用';

/** 组织记录（GET/POST/PUT /api/v1/organizations 的 items 元素）。 */
export interface Organization {
  id: string;
  tenantId: string;
  code: string;
  name: string;
  description: string;
  leader: string;
  memberCount: number;
  parentId: string | null;
  isRoot: boolean;
  status: OrgStatus;
  createdAt: string;
}

/** 主组织概览（租户级配额与主组织信息）。 */
export interface OrgRootSummary {
  code: string;
  name: string;
  memberCount: number;
  memberQuota: number;
  createdAt: string;
  storageUsed: string;
  storageQuota: string;
  storagePercent: number;
  subOrganizationsCount: number;
  subOrganizations: Array<{ name: string; memberCount: number }>;
}

export interface OrgListResponse {
  items: Organization[];
  total: number;
  rootSummary: OrgRootSummary | null;
  rules: string[];
}

/** 组织下的账号（GET /api/v1/users 的 items 元素，只取本页用到的字段）。 */
export interface OrgMember {
  id: string;
  email: string;
  displayName: string;
  role: string;
  roleLabel: string;
  orgId: string;
  orgName: string;
  status: string;
  presence: string;
}

export interface MemberListResponse {
  items: OrgMember[];
  total: number;
}

export interface OrgQuery {
  keyword?: string;
  status?: OrgStatus | '';
}

export interface OrganizationCreatePayload {
  name: string;
  code?: string;
  parentId?: string | null;
  leader?: string;
  description?: string;
}

export interface OrganizationUpdatePayload {
  name?: string;
  code?: string;
  parentId?: string | null;
  leader?: string;
  description?: string;
  status?: OrgStatus;
}

/** 组织列表：keyword 匹配名称 / 编码 / 负责人，status 只接受「启用 / 停用」。 */
export function listOrganizations(query: OrgQuery = {}): Promise<OrgListResponse> {
  const params = new URLSearchParams();
  const keyword = query.keyword?.trim();
  if (keyword) params.set('keyword', keyword);
  if (query.status) params.set('status', query.status);
  const suffix = params.toString();
  return api.request<OrgListResponse>(`/api/v1/organizations${suffix ? `?${suffix}` : ''}`);
}

export function createOrganization(payload: OrganizationCreatePayload): Promise<Organization> {
  return api.request<Organization>('/api/v1/organizations', { method: 'POST', json: payload });
}

export function updateOrganization(
  orgId: string,
  payload: OrganizationUpdatePayload,
): Promise<Organization> {
  return api.request<Organization>(`/api/v1/organizations/${encodeURIComponent(orgId)}`, {
    method: 'PUT',
    json: payload,
  });
}

export function deleteOrganization(orgId: string): Promise<{ ok: boolean; deletedOrgId: string }> {
  return api.request<{ ok: boolean; deletedOrgId: string }>(
    `/api/v1/organizations/${encodeURIComponent(orgId)}`,
    { method: 'DELETE' },
  );
}

/** 导出 CSV：接口返回 text/csv，apiRequest 会按文本原样返回。 */
export async function exportOrganizationsCsv(): Promise<string> {
  const payload = await api.request<unknown>('/api/v1/organizations/export');
  return typeof payload === 'string' ? payload : '';
}

/** 成员列表：用于按组织统计已开通账号与详情面板的成员展示。 */
export function listOrganizationMembers(): Promise<MemberListResponse> {
  return api.request<MemberListResponse>('/api/v1/users');
}

const ORG_ERROR_COPY: Record<
  Language,
  {
    codes: Record<string, string>;
    s403: string;
    s401: string;
    s404: string;
    s422Prefix: string;
    s422Fallback: string;
    httpFallback: (status: number) => string;
    genericFallback: string;
  }
> = {
  zh: {
    codes: {
      root_org_immutable: '根组织不可删除、停用或调整上级。',
      org_not_empty: '该组织下仍有成员或子组织，请先迁移或清空后再删除。',
      org_not_found: '目标组织不存在或已被删除。',
      permission_denied: '当前账号没有该操作权限（403），请联系平台管理员开通。',
      conflict: '组织名称或编码已存在，请修改后重试。',
      invalid_parent_org: '上级组织不存在，请重新选择。',
      org_cycle: '不能把组织挂到自身或其下级组织之下。',
    },
    s403: '当前账号没有该操作权限（403），请联系平台管理员开通。',
    s401: '登录状态已失效（401），请重新登录后再试。',
    s404: '目标组织不存在或已被删除。',
    s422Prefix: '提交内容不完整：',
    s422Fallback: '提交内容不完整或格式不正确（422）。',
    httpFallback: (status) => `请求失败（HTTP ${status}）`,
    genericFallback: '请求失败，请稍后重试。',
  },
  en: {
    codes: {
      root_org_immutable: 'Root organization cannot be deleted, disabled, or reparented.',
      org_not_empty: 'Remove all members and child organizations before deleting this organization.',
      org_not_found: 'Organization not found or already deleted.',
      permission_denied: 'Permission denied (403). Contact a platform administrator.',
      conflict: 'Organization name or code already exists.',
      invalid_parent_org: 'Parent organization not found. Choose another one.',
      org_cycle: 'An organization cannot be moved under itself or its descendants.',
    },
    s403: 'Permission denied (403). Contact a platform administrator.',
    s401: 'Session expired (401). Please sign in again.',
    s404: 'Organization not found or already deleted.',
    s422Prefix: 'Invalid input: ',
    s422Fallback: 'Incomplete or invalid input (422).',
    httpFallback: (status) => `Request failed (HTTP ${status})`,
    genericFallback: 'Request failed. Please try again later.',
  },
};

/** 写操作 / 读取失败的统一双语提示。 */
export function describeApiError(error: unknown, language: Language = 'zh'): string {
  const copy = ORG_ERROR_COPY[language];
  if (error instanceof ApiError) {
    if (error.code && copy.codes[error.code]) return copy.codes[error.code];
    if (error.status === 403) return copy.s403;
    if (error.status === 401) return copy.s401;
    if (error.status === 404) return copy.s404;
    if (error.status === 422) {
      const payload = error.payload as { detail?: Array<{ msg?: string; loc?: unknown[] }> } | undefined;
      const detail = Array.isArray(payload?.detail) ? payload?.detail[0] : undefined;
      if (detail?.msg) {
        const field = Array.isArray(detail.loc) ? detail.loc[detail.loc.length - 1] : '';
        return `${copy.s422Prefix}${String(field || '')} ${detail.msg}`.trim();
      }
      return copy.s422Fallback;
    }
    return error.message || copy.httpFallback(error.status);
  }
  if (error instanceof Error && error.message) return error.message;
  return copy.genericFallback;
}

/** 触发浏览器下载（CSV 导出用）。 */
export function downloadTextFile(filename: string, content: string): void {
  const blob = new Blob([content], { type: 'text/csv;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  URL.revokeObjectURL(url);
}
