/**
 * 工具审批接口封装（settings-approvals）。
 *
 * 汇总四路真实接口：
 *   GET/PUT /api/v1/ai/tool-approval-rules  审批策略主体与调用时间
 *   GET     /api/v1/ai/mcp/platform         平台 MCP 工具
 *   GET     /api/v1/ai/mcp/external         外部远程 MCP 工具
 *   GET     /api/v1/ai/skills               已安装 Skill
 */
import type { Language } from '../../../../host';
import { ApiError, api } from '../../../../lib/api';
import {
  buildToolCatalog,
  normalizeApprovalConfig,
  normalizeExternalMcpTools,
  normalizePlatformTools,
  normalizeSkills,
  type ApprovalConfig,
  type ToolCatalogItem,
} from './ToolApproval.types';

export const APPROVAL_RULES_PATH = '/api/v1/ai/tool-approval-rules';

export interface CatalogMissingFlags {
  platformMcp: boolean;
  externalMcp: boolean;
  skills: boolean;
}

export interface ApprovalSnapshot {
  config: ApprovalConfig;
  catalog: ToolCatalogItem[];
  missing: CatalogMissingFlags;
}

export type ApprovalSavePayload = Record<string, unknown>;

async function loadOptional(path: string): Promise<unknown> {
  try {
    return await api.request<unknown>(path);
  } catch {
    return null;
  }
}

export const toolApprovalApi = {
  async load(): Promise<ApprovalSnapshot> {
    const [rulesRaw, platformRaw, externalRaw, skillsRaw] = await Promise.all([
      api.request<unknown>(APPROVAL_RULES_PATH),
      loadOptional('/api/v1/ai/mcp/platform'),
      loadOptional('/api/v1/ai/mcp/external'),
      loadOptional('/api/v1/ai/skills'),
    ]);
    const config = normalizeApprovalConfig(rulesRaw);
    const platformTools = normalizePlatformTools(platformRaw);
    const externalTools = normalizeExternalMcpTools(externalRaw);
    const skills = normalizeSkills(skillsRaw);

    return {
      config,
      catalog: buildToolCatalog(
        config.toolRules,
        platformTools,
        externalTools,
        skills,
        config.lastCalledMap,
        config.builtinTools,
        config.callCountMap,
      ),
      missing: {
        platformMcp: platformRaw === null,
        externalMcp: externalRaw === null,
        skills: skillsRaw === null,
      },
    };
  },

  save(payload: ApprovalSavePayload): Promise<ApprovalConfig> {
    return api
      .request<unknown>(APPROVAL_RULES_PATH, { method: 'PUT', json: payload })
      .then(normalizeApprovalConfig);
  },
};

export function describeApprovalError(error: unknown, language: Language = 'zh'): string {
  const en = language === 'en';
  if (error instanceof ApiError) {
    if (error.status === 401) {
      return en ? 'Session expired. Please sign in again.' : '登录状态已失效，请重新登录后再试';
    }
    if (error.status === 403) {
      const detail = error.message && error.message !== 'HTTP 403' ? ` (${error.message})` : '';
      return en ? `Missing permission to modify approval policy${detail}` : `没有修改审批策略的权限${detail}`;
    }
    if (error.status === 404) {
      return error.message || (en ? 'Approval policy not found' : '审批策略配置不存在');
    }
    if (error.status === 422) {
      return error.message || (en ? 'Invalid approval policy payload' : '提交的审批策略格式不被接受');
    }
    if (error.status >= 500) {
      return en ? `Server error (${error.status}). Try again later.` : `服务端异常（${error.status}），请稍后重试`;
    }
    return error.message || (en ? `Request failed (${error.status})` : `请求失败（${error.status}）`);
  }
  if (error instanceof Error && error.message) return error.message;
  return en ? 'Request failed. Check your network and retry.' : '请求失败，请检查网络后重试';
}
