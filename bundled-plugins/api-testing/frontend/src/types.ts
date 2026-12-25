/** Shared types of the api-testing plugin frontend. */

export type Language = 'zh' | 'en';

/** Version range from the host's top-bar switcher: selected version, or every version. */
export type ScopePref = 'current' | 'all';

/** A project environment option handed over by the host (`host.project.environments`). */
export interface EnvOption {
  id: string;
  name: string;
  baseUrl?: string;
  isDefault?: boolean;
  /** 跳过 TLS 证书校验（环境配置统一管理；URL 导入跟随页头所选环境取用）。 */
  insecureSkipVerify?: boolean;
}

/** An execution node option visible to the current user (`nodes/list` via host `node:read`). */
export interface NodeOption {
  nodeId: string;
  name: string;
  status: string;
  osName?: string;
  arch?: string;
  scope?: string;
}

/** Link change mark pushed by the test-cases plugin (`links.notify_change@1`). */
export interface CaseChange {
  state: 'deleted' | 'changed';
  at: string;
  fields?: string[];
  by?: string;
}

/** Read-only snapshot of a linked test case (code/title/module/priority/status). */
export interface LinkedTestCase {
  id: string;
  code?: string;
  title?: string;
  module?: string;
  priority?: string;
  status?: string;
  change?: CaseChange;
}

/** One key/value row of the request editor (query, headers, form body). */
export interface KvRow {
  id: string;
  key: string;
  value: string;
  enabled: boolean;
  secret?: boolean;
  /** Saved secret: the clear value is not on the page, empty input means "keep as is". */
  hasValue?: boolean;
}

export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE' | 'HEAD' | 'OPTIONS';

export type HookType = 'setVar' | 'wait' | 'script' | 'sql';

/** sql 钩子的列变量：一列的（首行）值写进一个变量。 */
export interface HookColumnVariable {
  column: string;
  name: string;
}

/** One pre/post hook entry (`setVar` / `wait` / `script` / `sql`). */
export interface HookEntry {
  id: string;
  type: HookType;
  enabled: boolean;
  name?: string;
  /** setVar: variable value. */
  value?: string;
  /** wait: milliseconds (1..60000). */
  ms?: number;
  /** script: JS source (<=20000 chars). */
  code?: string;
  /** sql: statement text (<=20000 chars) with %s placeholders; {{variables}} are NOT
   * substituted into the statement — params below are bound as values (injection boundary). */
  sql?: string;
  /** sql: statement timeout in ms (1000..60000). */
  timeoutMs?: number;
  /** sql: one rendered value per %s placeholder, bound (never concatenated). */
  params?: string[];
  /** sql: whole result (JSON) into this variable. */
  resultVariable?: string;
  /** sql: first-row value of each listed column into a variable. */
  columnVariables?: HookColumnVariable[];
}

export type AuthType = 'none' | 'bearer' | 'basic' | 'apikey';

/** 统一后置操作：断言 / 变量提取与钩子（setVar / wait / script / sql）同列，按顺序执行。 */
export type PostOp =
  | ({ type: 'assert' } & Assertion)
  | ({ type: 'extract' } & VariableExtract)
  | HookEntry;

export function isAssertOp(op: PostOp): op is { type: 'assert' } & Assertion {
  return op.type === 'assert';
}

export function isExtractOp(op: PostOp): op is { type: 'extract' } & VariableExtract {
  return op.type === 'extract';
}

/** 场景步骤（升级模型）：case 引用接口用例，wait 是场景级定时；逐条可停用。 */
export interface ScenarioStep {
  id: string;
  type: 'case' | 'wait';
  enabled: boolean;
  itemId?: string;
  ms?: number;
}

export type ScenarioFailureStrategy = 'continue' | 'stop';

/** 场景级 CSV 数据集：表头列名为变量名，每个数据行按顺序把整条场景跑一遍。 */
export interface ScenarioDataset {
  filename: string;
  columns: string[];
  rows: string[][];
}

export interface RequestAuth {
  type: AuthType;
  token?: string;
  username?: string;
  password?: string;
  key?: string;
  value?: string;
  in?: 'header' | 'query';
}

export type BodyType = 'none' | 'json' | 'form' | 'multipart' | 'raw';

/** One form-data field: a text value or a reference to an uploaded local file. */
export interface MultipartField {
  id: string;
  key: string;
  type: 'text' | 'file';
  value: string;
  fileId: string;
  filename: string;
  enabled: boolean;
}

/** The rendered request shape shared by the debug console and API cases. */
export interface RequestPayload {
  method: HttpMethod;
  path: string;
  contentType?: string;
  query: KvRow[];
  headers: KvRow[];
  pathParams: { name: string; value: string }[];
  auth: RequestAuth;
  bodyType: BodyType;
  body: string;
  pre: HookEntry[];
  post: PostOp[];
}

export type AssertSource = 'status' | 'json' | 'header' | 'text' | 'time';

export interface Assertion {
  id: string;
  source: AssertSource;
  property: string;
  operator: string;
  value: string;
  /** 统一后置操作列表里的启停（独立断言数组没有这个字段）。 */
  enabled?: boolean;
}

export type ExtractSource = 'json' | 'header' | 'text' | 'status';

export interface VariableExtract {
  id: string;
  variable: string;
  source: ExtractSource;
  property: string;
  /** 统一后置操作列表里的启停（独立提取数组没有这个字段）。 */
  enabled?: boolean;
}

export interface AssertionOutcome {
  id?: string;
  source: AssertSource;
  property?: string;
  operator: string;
  expected: string;
  actual?: string;
  ok?: boolean;
  error?: string;
}

export interface ExtractOutcome {
  variable: string;
  value: string;
}

/** One row of console output produced by pre/post hook scripts. */
export interface HookLogRow {
  phase: 'pre' | 'post';
  level: 'log' | 'info' | 'warn' | 'error';
  message: string;
}
