/* ---- Shared types for the test-cases plugin frontend ---- */

export type Language = 'zh' | 'en';
export type CaseStatus = 'pending' | 'approved' | 'rejected';
export type Priority = 'P0' | 'P1' | 'P2';

/** The backend's canonical step shape (cases/get, exports and AI tools all use `expected`). */
export interface CaseStep {
  no?: number;
  action: string;
  expected: string;
}

export interface ReqSnapshot {
  id: string;
  code: string;
  title: string;
  documentId?: string;
  documentName?: string;
  moduleId?: string;
  moduleName?: string;
  change?: { state: 'deleted' | 'changed'; at?: string; reason?: string } | null;
}

export interface CaseHistoryEntry {
  at?: string;
  by?: string;
  action?: string;
  note?: string;
  fields?: string[];
}

export interface TestCase {
  id: string;
  code: string;
  title: string;
  module: string;
  priority: Priority | string;
  status: CaseStatus | string;
  origin?: string;
  preconditions?: string;
  steps?: CaseStep[];
  stepsCount?: number;
  remark?: string;
  tags?: string[];
  createdBy?: string;
  updatedAt: string;
  createdAt?: string;
  versionId?: string;
  versionName?: string;
  requirementCount?: number;
  requirementIds?: string[];
  requirements?: ReqSnapshot[];
  history?: CaseHistoryEntry[];
  historyTruncated?: boolean;
}

/** 用例列表服务端排序白名单键（与后端 cases/list 的 sortBy 白名单一致）。 */
export type CaseSortKey =
  | 'code'
  | 'title'
  | 'module'
  | 'priority'
  | 'status'
  | 'creator'
  | 'updatedAt'
  | 'version';

/** One linked-requirement row in the server's flat index. */
export interface TreeReqIndexNode {
  id: string;
  code: string;
  title: string;
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
  count: number;
  change: string;
  changeReason?: string;
  /** Requirements-plugin revision tag ('new' | 'modified' | ''); the picker rows carry it. */
  changeTag?: string;
}

export interface TreeIndex {
  requirements: TreeReqIndexNode[];
  truncated?: boolean;
}

/** One document (with its functional modules) from the Requirements plugin's documents.list@1. */
/** One live requirement point of a catalog module (documents.list `withRequirements`), seeding
 * the case tree so it shows the requirement-side structure even where no case links yet. */
export interface RequirementDocPoint {
  id: string;
  code: string;
  title: string;
  /** Raw revision tag from Requirements Management ('new' | 'modified' | ''). */
  changeTag?: string;
}

export interface RequirementDocModule {
  moduleId: string;
  moduleName: string;
  /** Live requirement points of the module (absent when the provider did not send them). */
  requirements?: RequirementDocPoint[];
}

export interface RequirementDocCatalog {
  documentId: string;
  documentName: string;
  modules: RequirementDocModule[];
}

/** One module path with its case count in the directory tree index. */
export interface ModuleTreeEntry {
  name: string;
  count: number;
}

/** Per-module counts plus the cases with no module, from `cases/list?withModuleTree`. */
export interface ModuleIndex {
  modules: ModuleTreeEntry[];
  unclassified: number;
}

/** Active module-directory selection: a subtree (the dir and descendants) or unclassified. */
export type ModuleFilter = { kind: 'subtree'; path: string } | { kind: 'unclassified' };

/** Client-side document grouping for the navigation tree. */
export interface TreeDocNode {
  documentId: string;
  documentName: string;
  modules: TreeModuleNode[];
  requirementIds: string[];
}

export interface TreeModuleNode {
  moduleId: string;
  moduleName: string;
  requirements: TreeReqNode[];
  requirementIds: string[];
}

export interface TreeReqNode {
  requirementId: string;
  code: string;
  title: string;
  caseCount: number;
  change: string;
  changeReason?: string;
  /** Raw revision tag from Requirements Management ('new' | 'modified' | ''); picker rows only. */
  changeTag?: string;
}

/** Scope-wide counts behind the page's stat chips (cases/list `withStats`). */
export interface CaseStats {
  total: number;
  pending: number;
  approved: number;
  rejected: number;
}

export interface CaseListResponse {
  items: TestCase[];
  total: number;
  returned: number;
  modules?: string[];
  tree?: TreeIndex;
  stats?: CaseStats;
  moduleTree?: ModuleIndex;
}

export interface RequirementCandidate {
  id: string;
  code: string;
  title: string;
  priority: string;
  moduleName: string;
  description: string;
  documentId: string;
  documentName: string;
  docVersionId: string;
  moduleId: string;
  /** Project version the row belongs to（requirements.list@1 行自带；全部版本范围下标标签用）。 */
  projectVersionId?: string;
  projectVersionName?: string;
  /** Raw requirement change tag from Requirements Management ('deleted' | 'modified' | ''). */
  changeTag?: string;
  changeReason?: string;
}

export interface AiSuggestion {
  key: string;
  field: string;
  reason: string;
  value: string | CaseStep[];
}

export interface AiJobBatch {
  id?: string;
  index: number;
  status: 'pending' | 'running' | 'done' | 'failed' | 'cancelled' | 'interrupted';
  requirementIds?: string[];
  codes?: string[];
  error?: string;
  itemCount?: number;
}

export interface AiJobProgress {
  requirementCount?: number;
  batchCount?: number;
  doneBatches?: number;
  failedBatches?: number;
  interruptedBatches?: number;
  cancelledBatches?: number;
  pendingBatches?: number;
  itemCount?: number;
  rejectedCount?: number;
}

/** 生成任务某一批对应的系统对话会话（回合开跑后由服务端随任务视图下发，按批次序）。 */
export interface AiJobChatSession {
  batchIndex: number;
  sessionId: string;
}

export interface AiJobView {
  id: string;
  status: 'pending' | 'running' | 'done' | 'partial' | 'interrupted' | 'failed' | 'cancelled';
  driver?: string;
  batches: AiJobBatch[];
  /** 任务 runner 还在驱动时才带；页面在首个会话出现时打开 AI 对话面板并聚焦它。 */
  chatSessions?: AiJobChatSession[];
  progress?: AiJobProgress;
  requirements?: { id: string; code: string; title: string }[];
  items?: TestCase[];
  rejected?: unknown[];
  warnings?: string[];
  truncated?: boolean;
  applied?: boolean;
  appliedCount?: number;
  caseChanges?: unknown[];
  applyError?: string;
  language?: Language;
  driverId?: string;
  concurrency?: number;
  createdAt?: string;
  updatedAt?: string;
}

export interface ImportPreviewSample {
  row?: number;
  title: string;
  module?: string;
  priority?: string;
  stepsCount?: number;
}

export interface ImportPreview {
  total: number;
  valid: number;
  invalid: number;
  sample?: ImportPreviewSample[];
  errors: { row: number; code: string; detail?: string; message?: string }[];
  errorsTruncated?: boolean;
}

export interface HostContext {
  surface: 'page' | 'card';
  lang: Language;
  dark: boolean;
  projectId: string;
  projectName: string;
  userId: string;
  userDisplayName: string;
  versionId: string;
  versionName: string;
  versions: { id: string; name: string; status: string }[];
  cardSize: 'small' | 'medium';
  scopePref: 'current' | 'all';
  slot?: { w: number; h: number; size: string };
  navigation?: { caseId?: string } | null;
}
