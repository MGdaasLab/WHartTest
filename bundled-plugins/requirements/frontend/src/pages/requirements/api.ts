import { invoke as baseInvoke, aiComplete, pluginCall, listAvailable, loadMediaUrl, downloadDocumentOriginal } from '../../api';
import type {
  CompareReport, DocReview, LinkedCasesEntry, PageRunRow, Requirement, RequirementDocVersion,
  RequirementDocument, ReviewDimension, RequirementModule,
} from '../../types';
import { effectiveProjectVersionId } from './utils/format';

export interface ImportPreviewResult {
  ok?: boolean;
  suggestedName?: string;
  suggestedVersion?: string;
  activeModuleLevel?: number | null;
  headingLevels?: Array<{ level: number; count: number }>;
  detectedModules?: Array<{ moduleIndex: number; name: string; requirementCount?: number }>;
  stats?: Record<string, unknown>;
  warnings?: string[];
  diff?: { changeKind?: string; changeRatio?: number; addedLines?: number; removedLines?: number } | null;
  [key: string]: unknown;
}

export interface ImportResult {
  ok?: boolean;
  document?: { id: string; name?: string };
  createdModules?: number;
  createdRequirements?: number;
  [key: string]: unknown;
}

export interface UploadVersionResult {
  ok?: boolean;
  versionLabel?: string;
  changedRequirements?: Array<{ id: string; code?: string; title?: string }>;
  [key: string]: unknown;
}

export const TEST_CASES_PLUGIN_ID = 'com.wharttest.test-cases';
export const CASES_CREATE_EXPORT = 'cases.create@1';
export const CASES_LIST_EXPORT = 'cases.list_by_requirements@1';
export const REQUIREMENT_CHANGE_EXPORT = 'cases.notify_requirement_change@1';
// 「关联用例」第二组数据源：UI 自动化插件的分页用例接口（requirementIds 批量筛选）。
export const UI_AUTOMATION_PLUGIN_ID = 'com.wharttest.ui-automation';
export const UI_CASES_LIST_EXPORT = 'cases.list@1';

export interface RequestOptions {
  lang?: 'zh' | 'en';
  scope?: 'current' | 'all';
  versionId?: string;
}

function pv(o?: RequestOptions): string | undefined {
  if (!o) return undefined;
  return effectiveProjectVersionId(o.scope || 'current', o.versionId || '') || undefined;
}

export const api = {
  listDocuments: () =>
    baseInvoke<{ ok: boolean; items: RequirementDocument[]; total: number }>('documents/list', 'GET', {}),

  getDocument: (id: string, versionId?: string) =>
    baseInvoke<{ ok: boolean; document: RequirementDocument }>('documents/get', 'GET', { id, versionId: versionId || undefined }),

  documentVersions: (id: string) =>
    baseInvoke<{ ok: boolean; versions: RequirementDocVersion[]; document?: RequirementDocument }>('documents/versions', 'GET', { id }),

  diffDocuments: (params: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; diff?: Record<string, unknown>; error?: string }>('documents/diff', 'GET', params),

  deleteDocument: (id: string) =>
    baseInvoke<{ ok: boolean; requirementIds?: string[] }>('documents/delete', 'POST', { id }),

  deleteDocumentVersion: (documentId: string, versionId: string) =>
    baseInvoke<{ ok: boolean }>('documents/version-delete', 'POST', { documentId, versionId }),

  detectPreview: (payload: Record<string, unknown>) =>
    baseInvoke<ImportPreviewResult>('documents/detect-preview', 'POST', payload),

  importDocument: (payload: Record<string, unknown>) =>
    baseInvoke<ImportResult>('documents/import', 'POST', payload),

  uploadDocumentVersion: (payload: Record<string, unknown>) =>
    baseInvoke<UploadVersionResult>('documents/upload-version', 'POST', payload),

  updateDocument: (payload: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; document: RequirementDocument }>('documents/update', 'POST', payload),

  updateModule: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('modules/update', 'POST', payload),

  deleteModule: (id: string) =>
    baseInvoke<{ ok: boolean }>('modules/delete', 'POST', { id }),

  listRequirements: (params: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; items: Requirement[]; total: number; stats?: Record<string, unknown>; modules?: string[] }>('requirements/list', 'GET', params),

  getRequirement: (id: string) =>
    baseInvoke<{ ok: boolean; requirement: Requirement; history?: Array<Record<string, unknown>> }>('requirements/get', 'GET', { id }),

  createRequirement: (payload: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; requirement: Requirement }>('requirements/create', 'POST', payload),

  updateRequirement: (payload: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; requirement: Requirement }>('requirements/update', 'POST', payload),

  batchRequirements: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('requirements/batch', 'POST', payload),

  deleteRequirement: (id: string) =>
    baseInvoke<{ ok: boolean }>('requirements/delete', 'POST', { id }),

  archiveRequirement: (id: string) =>
    baseInvoke<{ ok: boolean }>('requirements/archive', 'POST', { id }),

  restoreRequirement: (id: string) =>
    baseInvoke<{ ok: boolean }>('requirements/restore', 'POST', { id }),

  listReviewDimensions: (lang: 'zh' | 'en') =>
    baseInvoke<{ ok: boolean; dimensions: ReviewDimension[]; concurrency?: number }>('review-dimensions/list', 'GET', { language: lang }),

  updateReviewDimension: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('review-dimensions/update', 'POST', payload),

  createReviewDimension: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('review-dimensions/create', 'POST', payload),

  deleteReviewDimension: (id: string) =>
    baseInvoke<Record<string, unknown>>('review-dimensions/delete', 'POST', { id }),

  resetReviewDimensions: (lang: 'zh' | 'en') =>
    baseInvoke<Record<string, unknown>>('review-dimensions/reset', 'POST', { language: lang }),

  setReviewConcurrency: (concurrency: number) =>
    baseInvoke<Record<string, unknown>>('review-dimensions/set-config', 'POST', { concurrency }),

  getDocReview: (documentId: string) =>
    baseInvoke<{ ok: boolean; review?: DocReview; issues?: Array<Record<string, unknown>>; document?: RequirementDocument }>('documents/review/get', 'GET', { documentId }),

  exportDocReview: (documentId: string, format: string, lang: 'zh' | 'en') =>
    baseInvoke<Record<string, unknown>>('documents/review/export', 'GET', { documentId, format, language: lang }),

  applyDocReviewAi: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('documents/review/apply-ai', 'POST', payload),

  listIssues: (params: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('reviews/issues/list', 'GET', params),

  getCompareAlign: (params: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; comparison?: Record<string, unknown> }>('compare/align/get', 'GET', params),

  saveCompareAlign: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('compare/align/save', 'POST', payload),

  getDocDiffAnalysis: (params: Record<string, unknown>) =>
    baseInvoke<{ ok: boolean; analysis?: Record<string, unknown> }>('compare/doc-diff/get', 'GET', params),

  saveDocDiffAnalysis: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('compare/doc-diff/save', 'POST', payload),

  pageRuns: (params: Record<string, unknown> = {}) =>
    baseInvoke<{ ok: boolean; runs: PageRunRow[]; serverNow?: number; concurrency?: number }>('ai/page-runs', 'GET', params),

  savePageRun: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/page-run-save', 'POST', payload, 15000),

  deletePageRun: (kind: string, runKey: string) =>
    baseInvoke<Record<string, unknown>>('ai/page-run-delete', 'POST', { kind, runKey }, 15000),

  prepareDocReview: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/prepare-doc-review', 'POST', payload),

  prepareDocDedupe: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/prepare-doc-dedupe', 'POST', payload),

  parseDocDedupe: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/parse-doc-dedupe', 'POST', payload),

  prepareDocDiffAnalysis: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/prepare-doc-diff-analysis', 'POST', payload),

  prepareReqCodeCompare: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/prepare-req-code-compare', 'POST', payload),

  prepareGenerateCases: (payload: Record<string, unknown>) =>
    baseInvoke<Record<string, unknown>>('ai/prepare-generate-cases', 'POST', payload),

  linkedCasesFor: async (requirementIds: string[], versionId?: string) => {
    const res = await pluginCall<{ ok?: boolean; byRequirement?: Record<string, LinkedCasesEntry>; truncated?: string[] }>(
      TEST_CASES_PLUGIN_ID, CASES_LIST_EXPORT,
      { requirementIds, projectVersionId: versionId || undefined },
    );
    return res && typeof res === 'object' ? res : { byRequirement: {} };
  },
} as const;

export {
  aiComplete, pluginCall, listAvailable, loadMediaUrl, downloadDocumentOriginal,
};
export type { CompareReport, Requirement, RequirementDocument, ReviewDimension };
export type { RequirementModule };
