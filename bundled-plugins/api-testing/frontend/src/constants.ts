import { DEFAULT_PAGE_SIZE as PAGINATION_PAGE_SIZE } from './components/pagination';

/** Shared constants, ported from the vanilla `ui/core.js`. */

/** 「不使用环境」选项值：空串表示「跟随默认环境」，不能用来表达「明确不选」。 */
export const ENV_NONE = '__none__';

export const SEARCH_DEBOUNCE_MS = 250;
/** 一句话说不完、要读好几秒的说明性提示（接口用例从场景里移除）停留的时间。 */
export const TOAST_LONG_MS = 7000;
/** 执行详情：运行中每秒拉一次 runs/get。 */
export const RUN_POLL_MS = 1000;
/** 执行记录列表：有进行中的执行时每 2.5 秒原地刷新。 */
export const RUN_LIST_POLL_MS = 2500;
/** 页面藏在后台（document.hidden）时两路轮询共同放缓到 10 秒一拍。 */
export const RUN_POLL_HIDDEN_MS = 10000;
/** 单次执行的请求预算上限（与 worker 的 MAX_RUN_ITEMS 对齐；场景按步骤数计），超出提示分批。 */
export const RUN_REQUEST_LIMIT = 500;
/** runs/get 一页结果的条数（契约 §9.3：默认前 100 条，带 resultsTotal / nextResultOffset）。 */
export const RESULT_PAGE_SIZE = 100;
export const DEFAULT_PAGE_SIZE = PAGINATION_PAGE_SIZE;
/** 文件与 URL 导入的文档体积上限（worker 侧同样把关）。 */
export const MAX_IMPORT_BYTES = 20 * 1024 * 1024;
/** form-data 文件字段单文件上限（worker 侧同限；发送器整包 5 MB 上限留出字段与信封余量）。 */
export const MAX_UPLOAD_FILE_BYTES = 4 * 1024 * 1024;
/** 场景 CSV 数据集文件体积上限（worker 侧同限；解析后行 / 列数据另有上限）。 */
export const MAX_DATASET_FILE_BYTES = 1024 * 1024;

export const METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'] as const;
export const PRIORITIES = ['P0', 'P1', 'P2'] as const;
export const BODY_TYPES = ['none', 'json', 'form', 'multipart', 'raw'] as const;
export const ASSERT_SOURCES = ['status', 'json', 'header', 'text', 'time', 'variable'] as const;
export const EXTRACT_SOURCES = ['json', 'header', 'text', 'status'] as const;

/** 算子按来源分（与后端 executor.OPERATORS 一致：status / time 用 gte、lte，json 用 ge、le）。 */
export const OPERATORS: Record<string, string[]> = {
  status: ['eq', 'ne', 'in', 'lt', 'lte', 'gt', 'gte'],
  json: ['eq', 'ne', 'contains', 'notContains', 'exists', 'notExists', 'gt', 'lt', 'ge', 'le', 'regex', 'type'],
  header: ['eq', 'contains', 'exists', 'notExists', 'regex'],
  text: ['eq', 'contains', 'notContains', 'regex'],
  time: ['lt', 'lte', 'gt', 'ge'],
  // 变量断言：对钩子 / 提取写入的变量求值（数据库前置的结果断言走这里）。
  variable: ['eq', 'ne', 'in', 'contains', 'notContains', 'exists', 'notExists', 'gt', 'lt', 'ge', 'le', 'regex'],
};

/** 状态徽标会出现的全部取值；不在表里的落回中性样式，避免拼出任意类名。 */
export const PILL_KINDS = new Set([
  'queued', 'running', 'done', 'cancelled', 'failed',
  'draft', 'pending', 'approved', 'rejected',
  'passed', 'error', 'skipped',
]);

export const RUN_ACTIVE_STATUSES = new Set(['queued', 'running']);
export const RUN_FINAL_STATUSES = new Set(['done', 'cancelled', 'failed']);

export const DEFAULT_CONTENT_TYPES: Record<string, string> = {
  json: 'application/json',
  form: 'application/x-www-form-urlencoded',
  raw: 'text/plain',
};

/** 单方向钩子条数上限（worker 侧同限）。 */
export const HOOK_LIMIT = 20;
export const MAX_ASSERTIONS = 50;
export const MAX_EXTRACTS = 20;
/** 统一后置操作列表的总条数上限（与后端 executor.MAX_POST_OPS 对齐：20+50+20）。 */
export const MAX_POST_OPS_TOTAL = 90;
export const MAX_HOOK_CODE_CHARS = 20000;
export const MAX_HOOK_SQL_CHARS = 20000;
export const MAX_HOOK_COLUMN_VARS = 10;
export const MAX_HOOK_SQL_PARAMS = 20;
export const HOOK_SQL_DEFAULT_TIMEOUT_MS = 10000;
export const MAX_WAIT_MS = 60000;
