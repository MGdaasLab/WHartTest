/* Shared domain types for the requirements plugin frontend. */

export type Language = 'zh' | 'en';

export interface ProjectVersion {
  id: string;
  name: string;
  status?: string;
  createdAt?: string;
}

export interface HostNavigation {
  reqId?: string;
  caseId?: string;
  documentId?: string;
}

export interface RequirementModule {
  id: string;
  name: string;
  description?: string;
  requirementCount?: number;
  docId?: string;
  sectionId?: string;
  lineStart?: number;
  lineEnd?: number;
  /** 模块版本化标记（t-1120）：所在文档修订版 / 项目版本 / 首次出现修订版 / 软删除状态。 */
  docVersionId?: string;
  projectVersionId?: string;
  firstDocVersionId?: string;
  deleted?: boolean;
  deletedAtDocVersionId?: string;
}

export interface RequirementDocVersion {
  id: string;
  version?: string;
  versionLabel?: string;
  fileSize?: number;
  uploadedBy?: string;
  createdAt?: string;
  changeRate?: number;
  changeKind?: string;
  changeNote?: string;
  text?: string;
  outline?: { sections?: DocumentSection[] } | null;
  charCount?: number;
}

export interface DocumentSection {
  id?: string;
  title?: string;
  level?: number;
  lineStart?: number;
  lineEnd?: number;
  charCount?: number;
  children?: DocumentSection[];
}

export interface RequirementDocument {
  id: string;
  name: string;
  docType: string;
  currentVersion?: string;
  latestVersion?: string;
  fileSize?: number;
  uploader?: string;
  createdAt?: string;
  updatedAt?: string;
  projectVersionId?: string;
  projectVersionName?: string;
  status?: string;
  moduleCount?: number;
  requirementCount?: number;
  versionCount?: number;
  modules?: RequirementModule[];
  activeVersion?: RequirementDocVersion | null;
  versions?: RequirementDocVersion[];
  /** 文档各修订版的版本摘要（后端 versionsSummary）：任一修订关联的项目版本都算关联。 */
  versionsSummary?: Array<{
    id?: string;
    versionLabel?: string;
    projectVersionId?: string;
    projectVersionName?: string;
    createdAt?: string;
  }>;
  [key: string]: unknown;
}

export interface Requirement {
  id: string;
  code?: string;
  title: string;
  description?: string;
  acceptanceCriteria?: string[];
  priority?: string;
  status?: string;
  owner?: string;
  tags?: string[];
  projectVersionId?: string;
  projectVersionName?: string;
  documentId?: string;
  documentName?: string;
  moduleId?: string;
  moduleName?: string;
  docVersionId?: string;
  docVersionLabel?: string;
  changeTag?: string;
  archived?: boolean;
  createdAt?: string;
  updatedAt?: string;
  history?: Array<Record<string, unknown>>;
  latestReview?: Record<string, unknown> | null;
  requirements?: unknown;
  [key: string]: unknown;
}

/** 需求列表服务端排序白名单键（与后端 requirements/list 的 sortBy 白名单一致）。 */
export type RequirementSortKey =
  | 'code'
  | 'title'
  | 'module'
  | 'priority'
  | 'owner'
  | 'updated'
  | 'docver'
  | 'ver';

export interface RequirementListStats {
  activeTotal?: number;
  approved?: number;
  pending?: number;
  needsImprovement?: number;
  archived?: number;
  reviewRate?: number;
}

export interface DocumentListStats {
  total?: number;
  unreviewed?: number;
  reviewing?: number;
  approved?: number;
}

export interface LinkedCaseSummary {
  id: string;
  code: string;
  title: string;
  module?: string;
  priority?: string;
  status?: string;
  origin?: string;
  stepCount?: number;
  versionId?: string;
  versionName?: string;
  [key: string]: unknown;
}

export interface LinkedCasesEntry {
  total: number;
  cases: LinkedCaseSummary[];
}

export interface ReviewDimension {
  id: string;
  name: string;
  description?: string;
  enabled?: boolean;
  isDefault?: boolean;
  order?: number;
  [key: string]: unknown;
}

export interface ReviewCheck {
  dimensionId?: string;
  dimensionName?: string;
  item?: string;
  result?: string;
  comment?: string;
  suggestion?: string;
  [key: string]: unknown;
}

export interface ReviewIssue {
  id?: string;
  code?: string;
  title?: string;
  description?: string;
  severity?: string;
  dimensionId?: string;
  dimensionName?: string;
  location?: string;
  suggestion?: string;
  [key: string]: unknown;
}

export interface DocReview {
  id?: string;
  docId?: string;
  status?: string;
  score?: number;
  grade?: string;
  conclusion?: string;
  summary?: string;
  checks?: ReviewCheck[];
  issues?: ReviewIssue[];
  dimensions?: ReviewDimension[];
  createdAt?: string;
  updatedAt?: string;
  docVersionLabel?: string;
  dedupe?: unknown;
  [key: string]: unknown;
}

export interface CompareReport {
  model?: string;
  summary?: string;
  generatedAt?: string;
  updatedAt?: string;
  existingRequirements?: unknown[];
  uncovered?: unknown[];
  extraFeatures?: unknown[];
  missingInCode?: unknown[];
  removedInCode?: unknown[];
  risks?: unknown[];
  testFocus?: unknown[];
  [key: string]: unknown;
}

export interface PageRunRow {
  kind: string;
  runKey: string;
  status: string;
  progress?: Record<string, unknown> | null;
  startedAt?: string;
  updatedAtMs?: number;
  [key: string]: unknown;
}

export interface ToastMessage {
  id: number;
  message: string;
  tone: 'info' | 'success' | 'error' | 'warning';
}

export interface BridgeResponse {
  ok?: boolean;
  code?: string;
  message?: string;
  [key: string]: unknown;
}
