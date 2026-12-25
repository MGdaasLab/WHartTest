import { ApiError, api } from '../../../../lib/api';
import type { Language } from '../../../../host';

export const WORKFLOW_SOPS_CHANGED_EVENT = 'wharttest:sops-changed';

export type SopToolAccess = 'none' | 'readonly' | 'full';

/**
 * 流程 SOP 在执行侧只作「参考 / 地图」：AI 先看有没有匹配的指导，有就参考、没有就自由发挥。
 * 字段保持不变，但语义为：toolAccess = 建议工具、verifyCriteria = 自检要点；
 * modelId / maxAttempts / verifyEnabled 后端已不读取，前端仅原样保留历史值。
 */
export interface WorkflowSopStep {
  id: string;
  subject: string;
  subjectEn: string;
  description: string;
  /** 内置模板带的英文说明：英文画布优先显示，缺省回落中文说明（WHTEST-2580）。 */
  descriptionEn: string;
  toolAccess: SopToolAccess;
  modelId: string | null;
  verifyEnabled: boolean;
  verifyCriteria: string;
  maxAttempts: number;
}

export interface WorkflowSopRecord {
  id: string;
  name: string;
  nameEn: string;
  description: string;
  descriptionEn: string;
  instructions: string;
  defaultModelId: string | null;
  builtin: boolean;
  isDefault: boolean;
  updatedAt: string;
  steps: WorkflowSopStep[];
}

export interface WorkflowSopListResponse {
  items: WorkflowSopRecord[];
  total: number;
  defaultSopId: string;
}

export interface WorkflowSopPayload {
  id?: string;
  name: string;
  nameEn?: string;
  description?: string;
  descriptionEn?: string;
  instructions?: string;
  defaultModelId?: string | null;
  isDefault?: boolean;
  steps: WorkflowSopStep[];
}

export function notifySopsChanged(detail?: unknown): void {
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(WORKFLOW_SOPS_CHANGED_EVENT, { detail }));
  }
}

export function fetchSops(): Promise<WorkflowSopListResponse> {
  return api.request<WorkflowSopListResponse>('/api/v1/ai/sops');
}

export async function createSop(payload: WorkflowSopPayload): Promise<WorkflowSopRecord> {
  const created = await api.request<WorkflowSopRecord>('/api/v1/ai/sops', {
    method: 'POST',
    json: payload,
  });
  notifySopsChanged(created);
  return created;
}

export async function updateSop(
  sopId: string,
  payload: WorkflowSopPayload,
): Promise<WorkflowSopRecord> {
  const updated = await api.request<WorkflowSopRecord>(
    `/api/v1/ai/sops/${encodeURIComponent(sopId)}`,
    { method: 'PUT', json: payload },
  );
  notifySopsChanged(updated);
  return updated;
}

export async function setDefaultSop(sopId: string): Promise<WorkflowSopRecord> {
  const updated = await api.request<WorkflowSopRecord>(
    `/api/v1/ai/sops/${encodeURIComponent(sopId)}/default`,
    { method: 'POST' },
  );
  notifySopsChanged(updated);
  return updated;
}

export async function duplicateSop(sopId: string): Promise<WorkflowSopRecord> {
  const created = await api.request<WorkflowSopRecord>(
    `/api/v1/ai/sops/${encodeURIComponent(sopId)}/duplicate`,
    { method: 'POST', json: {} },
  );
  notifySopsChanged(created);
  return created;
}

export async function deleteSop(
  sopId: string,
): Promise<{ deleted: string; defaultSopId: string; remainingTotal: number }> {
  const result = await api.request<{
    deleted: string;
    defaultSopId: string;
    remainingTotal: number;
  }>(`/api/v1/ai/sops/${encodeURIComponent(sopId)}`, { method: 'DELETE' });
  notifySopsChanged(result);
  return result;
}

const SOP_ERROR_COPY: Record<
  Language,
  { codes: Record<string, string>; forbidden: string; network: string }
> = {
  zh: {
    codes: {
      invalid_sop_name: '流程名称不能为空',
      invalid_sop_id: '流程 ID 仅支持小写字母、数字、连字符和下划线',
      sop_id_conflict: '流程 ID 已存在，请换一个名称',
      sop_name_conflict: '已有同名流程，请换一个名称',
      invalid_sop_payload: '请求体必须为 JSON 对象',
      invalid_sop_steps: '每个流程 SOP 至少需要 1 个步骤',
      too_many_sop_steps: '单个流程 SOP 最多支持 12 个步骤',
      invalid_step_subject: '步骤标题不能为空',
      invalid_step_description: '步骤的目标与产出说明不能为空',
      invalid_step_id: '步骤标识仅支持字母、数字、连字符和下划线',
      duplicate_step_id: '步骤标识重复，请确保每步唯一',
      duplicate_step_subject: '步骤名称重复，请为每个步骤使用唯一名称',
      invalid_step_tool_access: '步骤工具权限档位无效（仅支持 none / readonly / full）',
      builtin_sop_immutable: '系统内置流程模板不可修改或删除，请先复制创建',
      sop_not_found: '目标流程 SOP 不存在或已被删除',
      sop_store_unavailable: '流程 SOP 数据库暂不可用，请检查 PostgreSQL 状态',
    },
    forbidden: '当前账号缺少 ai.model.manage 权限，无法修改流程 SOP',
    network: '请求失败，请检查网络连接或服务端状态',
  },
  en: {
    codes: {
      invalid_sop_name: 'Workflow SOP name cannot be empty',
      invalid_sop_id: 'SOP ID allows lowercase letters, digits, hyphens, and underscores',
      sop_id_conflict: 'SOP ID already exists',
      sop_name_conflict: 'A workflow SOP with this name already exists; pick another name',
      invalid_sop_payload: 'Request body must be a JSON object',
      invalid_sop_steps: 'Each workflow SOP requires at least 1 step',
      too_many_sop_steps: 'A workflow SOP supports up to 12 steps',
      invalid_step_subject: 'Step title cannot be empty',
      invalid_step_description: 'Step goal & output description cannot be empty',
      invalid_step_id: 'Step ID allows letters, digits, hyphens, and underscores',
      duplicate_step_id: 'Step IDs must be unique within a workflow SOP',
      duplicate_step_subject: 'Step titles must be unique within a workflow SOP; pick another name',
      invalid_step_tool_access: 'Invalid step tool access level (only none / readonly / full)',
      builtin_sop_immutable: 'Built-in template is read-only; duplicate it to customize',
      sop_not_found: 'Workflow SOP not found or already deleted',
      sop_store_unavailable: 'Workflow SOP storage is unavailable; check PostgreSQL status',
    },
    forbidden: 'Missing ai.model.manage capability to modify workflow SOPs',
    network: 'Request failed. Check your network or server status',
  },
};

export function describeSopError(err: unknown, language: Language): string {
  const copy = SOP_ERROR_COPY[language];
  if (err instanceof ApiError) {
    if (err.code && copy.codes[err.code]) {
      return copy.codes[err.code];
    }
    if (err.status === 403 || err.code === 'permission_denied') {
      return copy.forbidden;
    }
    if (err.message) return err.message;
  }
  if (err instanceof Error && err.message) return err.message;
  return copy.network;
}
