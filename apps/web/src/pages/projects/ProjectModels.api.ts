/**
 * 项目私有自定义模型 API（`/api/v1/projects/{projectId}/models*`）。
 *
 * 与平台模型池严格隔离：仅归属指定项目，凭据由服务端 AES-256-GCM 加密存储且响应只返回掩码。
 */
import { api } from '../../lib/api';
import {
  buildDraftTestPayload,
  buildRemoteModelsPayload,
  draftPayload,
  type AiModelDraft,
  type AiModelRecord,
  type FetchModelsResult,
  type ModelTestResult,
} from '../settings/panes/models/ModelConfigApi';

const enc = encodeURIComponent;

export interface ProjectModelsListResponse {
  items: AiModelRecord[];
  total: number;
  providers: string[];
}

export interface DeleteProjectModelResult {
  deleted: string;
  name: string;
  modelType: string;
  remainingTotal: number;
}

export const projectModelsApi = {
  list(projectId: string): Promise<ProjectModelsListResponse> {
    return api.request<ProjectModelsListResponse>(`/api/v1/projects/${enc(projectId)}/models`);
  },

  create(projectId: string, draft: AiModelDraft): Promise<AiModelRecord> {
    const payload = { ...draftPayload(draft), isDefault: false };
    return api.request<AiModelRecord>(`/api/v1/projects/${enc(projectId)}/models`, {
      method: 'POST',
      json: payload,
    });
  },

  update(projectId: string, modelId: string, draft: AiModelDraft): Promise<AiModelRecord> {
    const payload = { ...draftPayload(draft), isDefault: false };
    return api.request<AiModelRecord>(
      `/api/v1/projects/${enc(projectId)}/models/${enc(modelId)}`,
      { method: 'PUT', json: payload },
    );
  },

  setEnabled(projectId: string, modelId: string, enabled: boolean): Promise<AiModelRecord> {
    return api.request<AiModelRecord>(
      `/api/v1/projects/${enc(projectId)}/models/${enc(modelId)}`,
      { method: 'PUT', json: { enabled } },
    );
  },

  remove(projectId: string, modelId: string): Promise<DeleteProjectModelResult> {
    return api.request<DeleteProjectModelResult>(
      `/api/v1/projects/${enc(projectId)}/models/${enc(modelId)}`,
      { method: 'DELETE' },
    );
  },

  testSaved(projectId: string, modelId: string): Promise<ModelTestResult> {
    return api.request<ModelTestResult>(
      `/api/v1/projects/${enc(projectId)}/models/${enc(modelId)}/test`,
      { method: 'POST' },
    );
  },

  testDraft(projectId: string, draft: AiModelDraft): Promise<ModelTestResult> {
    return api.request<ModelTestResult>(`/api/v1/projects/${enc(projectId)}/models/test`, {
      method: 'POST',
      json: buildDraftTestPayload(draft),
    });
  },

  fetchRemoteModels(projectId: string, draft: AiModelDraft): Promise<FetchModelsResult> {
    return api.request<FetchModelsResult>(
      `/api/v1/projects/${enc(projectId)}/models/fetch-models`,
      {
        method: 'POST',
        json: buildRemoteModelsPayload(draft),
      },
    );
  },
};
