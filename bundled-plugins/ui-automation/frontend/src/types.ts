/* ---- Shared domain types for the UI Automation plugin frontend ---- */

export type Language = 'zh' | 'en';
export type TabKey = 'cases' | 'suites' | 'runs';
export type VersionScope = 'current' | 'all';

export interface HostVersion {
  id: string;
  name: string;
  status?: string;
}

/* ---------- Locators ---------- */

export type LocatorStrategy =
  | 'testid'
  | 'role'
  | 'label'
  | 'placeholder'
  | 'text'
  | 'css'
  | 'xpath';

export interface Locator {
  strategy: LocatorStrategy | string;
  value: string;
}

/* ---------- UI cases / steps ---------- */

export type StepAction =
  | 'goto'
  | 'click'
  | 'dblclick'
  | 'fill'
  | 'type'
  | 'clear'
  | 'press'
  | 'select'
  | 'check'
  | 'uncheck'
  | 'hover'
  | 'wait'
  | 'scroll'
  | 'screenshot'
  | 'extract'
  | 'assert'
  | 'ai_hint';

export type AssertType =
  | 'visible'
  | 'hidden'
  | 'enabled'
  | 'disabled'
  | 'checked'
  | 'textContains'
  | 'textEquals'
  | 'valueEquals'
  | 'attrEquals'
  | 'urlContains'
  | 'urlEquals'
  | 'titleContains'
  | 'countEquals';

export type ExtractSource = 'text' | 'value' | 'attr' | 'url' | 'title' | 'count';

export interface UiStep {
  id: string;
  no: number;
  name: string;
  action: StepAction | string;
  locator: Locator;
  /** upload 步骤引用的基座文件服务文件（用户上传并持久化） */
  fileId?: string;
  fileName?: string;
  value: string;
  expected: string;
  assertType: AssertType | string;
  attrName: string;
  extractSource: ExtractSource | string;
  extractVar: string;
  timeoutMs: number;
  screenshot: boolean;
  continueOnFail: boolean;
  disabled: boolean;
  note: string;
}

export interface CaseHistoryEntry {
  at?: string;
  by?: string;
  action?: string;
  note?: string;
  fields?: string[];
}

export interface LatestExec {
  status: 'passed' | 'failed' | 'error' | string;
  runCode: string;
  runAt: string;
}

/** 跨插件导入来源条目（test-cases / requirements 开放接口的宽松投影，仅页面展示与转交摘要用）。 */
export interface InteropItem {
  id: string;
  code?: string;
  title?: string;
  name?: string;
  description?: string;
  preconditions?: string;
  steps?: unknown;
  documentId?: unknown;
  documentName?: unknown;
  moduleId?: unknown;
  moduleName?: unknown;
  requirements?: unknown;
  [key: string]: unknown;
}

/** 导入条目的层级坐标（documentId→moduleId 两级分组；空串 = 无归属，落兜底组）。 */
export interface InteropCoords {
  documentId: string;
  documentName: string;
  moduleId: string;
  moduleName: string;
}

/** 「从测试用例导入」清单树的模块分组（moduleId 空串 = 「未分配」兜底组，组内固定垫底）。 */
export interface ImportTreeModuleGroup {
  /** 树 key（`doc:<documentId>#mod:<moduleId>`；兜底组 id 段为空串）。 */
  key: string;
  moduleId: string;
  moduleName: string;
  items: InteropItem[];
}

/**
 * 「从测试用例导入」清单树的文档分组（documentId 空串 = 「未关联文档」兜底组，固定垫底）。
 * 常规文档组只占 modules；兜底文档组（无文档归属）把条目直接挂在 items（不再分模块层）。
 */
export interface ImportTreeDocGroup {
  /** 树 key（`doc:<documentId>`；兜底组为 `doc:`）。 */
  key: string;
  documentId: string;
  documentName: string;
  modules: ImportTreeModuleGroup[];
  items: InteropItem[];
}

/** 用例 ↔ 需求关联快照（t-1274 切片 A）：id 必有，坐标字段缺省为空。 */
export interface CaseRequirementRef {
  id: string;
  code: string;
  title: string;
  documentId?: string;
  documentName?: string;
  moduleId?: string;
  moduleName?: string;
}

export interface UiCase {
  id: string;
  versionId: string;
  code: string;
  name: string;
  /** 末级目录名（展示 / 排序用）；目录归属以 moduleId 为准。 */
  module: string;
  /** 所属目录 id（ui_modules.id）；空串 = 未分组。 */
  moduleId: string;
  priority: string;
  origin: string;
  description: string;
  tags: string[];
  stepCount: number;
  sourceRef?: Record<string, unknown>;
  whartUiGoal: string;
  whartUiGoalStale: boolean;
  createdBy: string;
  createdAt: string;
  updatedAt: string;
  /* Detail-only fields (cases/get) */
  preconditions?: string;
  steps?: UiStep[];
  history?: CaseHistoryEntry[];
  /** 关联需求快照：详情行全量、列表行前 5 条预览（t-1274 切片 A）。 */
  requirements?: CaseRequirementRef[];
  /** 关联需求真实总数（列表行；详情行缺省 = requirements.length）。 */
  requirementCount?: number;
  /* List-only field (cases/list) */
  latestExec?: LatestExec | null;
}

/** 目录实体（左侧树 / 用例归属）：ui_modules 行投影；caseCount 为自身 + 全部子孙的项目全量用例计数。 */
export interface ModuleItem {
  id: string;
  name: string;
  /** 层级（t-1242）：上级目录 id，空串 = 顶级。名称只在同一上级下唯一。 */
  parentId?: string;
  caseCount?: number;
  createdBy?: string;
  createdAt?: string;
  updatedAt?: string;
}

export interface CaseListResponse {
  items: UiCase[];
  total: number;
  page: number;
  pageSize: number;
  /** 「全部用例」的项目全量用例数（含未分组，与 modules[].caseCount 同口径，不随筛选变化）。 */
  allCount?: number;
  /** 目录元数据：左侧目录树的唯一来源（平铺行，前端按 parentId 组树）。 */
  modules?: ModuleItem[];
  /** 模型并发（t-1316）：宿主注入的 _host.aiLimits.concurrency，页面分批转交的每批条目数。 */
  aiConcurrency?: number;
}

/* ---------- Suites ---------- */

export interface SuiteCaseRef extends Partial<UiCase> {
  id: string;
  code: string;
  name: string;
  deleted?: boolean;
}

export interface Suite {
  id: string;
  versionId: string;
  code: string;
  name: string;
  description: string;
  caseIds: string[];
  caseCount: number;
  stopOnFail: boolean;
  createdBy: string;
  createdAt: string;
  updatedAt: string;
  cases?: SuiteCaseRef[];
}

export interface SuiteListResponse {
  items: Suite[];
  total: number;
  page: number;
  pageSize: number;
}

/* ---------- Runs / artifacts ---------- */

export type RunStatus = 'queued' | 'running' | 'done' | 'cancelled' | 'failed';
export type StepStatus = 'passed' | 'failed' | 'error' | 'skipped';

export interface RunStep {
  stepId: string;
  no: number;
  name: string;
  action: string;
  target: string | null;
  value: string;
  status: StepStatus | string;
  durationMs: number;
  message: string;
  screenshotId: string;
  locatorHealed: boolean;
  usedLocator: Locator | null;
  extracted: unknown;
  domSnapshot: string;
  blockedRequests: unknown[];
}

export interface RunCaseResult {
  caseId: string;
  code: string;
  name: string;
  status: StepStatus | string;
  durationMs: number;
  message: string;
  steps: RunStep[];
  lastUrl: string;
  screenshotId?: string;
  screenshotIds?: string[];
  screenshotNames?: string[];
  blockedRequests?: unknown[];
  goalBackfilled?: boolean;
  goalStale?: boolean;
  traceArtifactId?: string;
}

export interface Run {
  id: string;
  versionId: string;
  code: string;
  name: string;
  status: RunStatus | string;
  environmentId: string;
  environmentName: string;
  nodeId: string;
  nodeName: string;
  browser: string;
  headless: boolean;
  engine: 'playwright' | 'whart-ui' | string;
  caseIds: string[];
  suiteIds: string[];
  total: number;
  passed: number;
  failed: number;
  error: number;
  skipped: number;
  passRate: number | null;
  durationMs: number;
  errorMessage: string;
  createdBy: string;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  results?: RunCaseResult[];
}

export interface RunListResponse {
  items: Run[];
  total: number;
  page: number;
  pageSize: number;
}

export interface Artifact {
  id?: string;
  mimeType: string;
  sizeBytes?: number;
  filename?: string;
  dataBase64?: string;
  chunked?: boolean;
}

/* ---------- Engine / status ---------- */

export interface EngineStatus {
  ready: boolean;
  playwrightInstalled?: boolean;
  playwrightVersion?: string;
  browserReady?: boolean;
  browserSource?: string;
  browserPath?: string;
  hint?: string;
}

export interface SetupState {
  state: 'idle' | 'installing' | 'initializing' | 'ready' | 'skipped' | 'failed' | string;
  phase?: string;
  missing?: unknown;
  errorCode?: string;
  jobId?: string;
  reason?: string;
  hint?: string;
  message?: string;
  error?: string;
  messageDetail?: string;
  errorDetail?: string;
}

export interface StatusCounts {
  cases: number;
  suites: number;
  runs: number;
}

export interface StatusResponse {
  hasVersion?: boolean;
  versionScope?: 'current' | 'all';
  counts?: Partial<StatusCounts>;
  lastRun?: Run | null;
  activeRunId?: string | null;
  engine?: EngineStatus;
  onlineNodeCount?: number;
}

/* ---------- Project environments / execution nodes ---------- */

export interface EnvironmentOption {
  id: string;
  name: string;
  baseUrl: string;
  isDefault?: boolean;
}

export interface LegacyEnvironment {
  id?: string;
  name?: string;
  baseUrl?: string;
  isDefault?: boolean;
}

export interface MissingEnvironment {
  name: string;
  baseUrl: string;
}

export interface ExecutionNode {
  nodeId: string;
  name?: string;
  status?: string;
  osName?: string;
  arch?: string;
  scope?: string;
  ownerUserId?: string;
  [key: string]: unknown;
}

export interface LegacyEnvironmentsResponse {
  items: LegacyEnvironment[];
  total?: number;
}