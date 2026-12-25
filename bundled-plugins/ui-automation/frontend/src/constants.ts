/* ---- Shared domain constants (kept aligned with store.py / worker.py) ---- */

export const PRIORITIES = ['P0', 'P1', 'P2'] as const;

export const STEP_ACTIONS = [
  'goto', 'click', 'dblclick', 'fill', 'type', 'clear', 'upload', 'press',
  'select', 'check', 'uncheck', 'hover', 'wait', 'scroll',
  'screenshot', 'extract', 'assert', 'ai_hint',
] as const;

/** 下拉展示顺序对齐旧前端 core.js（store.py 的合法值集合一致）。 */
export const LOCATOR_STRATEGIES = ['testid', 'role', 'label', 'placeholder', 'text', 'css', 'xpath'] as const;

export const ASSERT_TYPES = [
  'visible', 'hidden', 'enabled', 'disabled', 'checked',
  'textContains', 'textEquals', 'valueEquals', 'attrEquals',
  'urlContains', 'urlEquals', 'titleContains', 'countEquals',
] as const;

export const EXTRACT_SOURCES = ['text', 'value', 'attr', 'url', 'title', 'count'] as const;

export const ACTIONS_NEED_LOCATOR: ReadonlySet<string> = new Set([
  'click', 'dblclick', 'fill', 'type', 'clear', 'upload', 'select', 'check', 'uncheck', 'hover', 'ai_hint',
]);

export const ACTIONS_NEED_VALUE: ReadonlySet<string> = new Set([
  'goto', 'fill', 'type', 'press', 'select', 'wait', 'scroll', 'ai_hint',
]);

export const ASSERT_NO_LOCATOR: ReadonlySet<string> = new Set([
  'urlContains', 'urlEquals', 'titleContains',
]);

export const ASSERT_NO_EXPECTED: ReadonlySet<string> = new Set([
  'visible', 'hidden', 'enabled', 'disabled', 'checked',
]);

/** 状态徽标（ua-pill，WHTEST-2413 与接口测试执行记录统一）会出现的全部取值；
 * 不在表里的落回中性样式，避免拼出任意类名。 */
export const PILL_KINDS = new Set([
  'queued', 'running', 'done', 'cancelled', 'failed',
  'passed', 'error', 'skipped',
]);

/** 列表接口默认每页 20 条（旧前端 cases/suites/runs 一致）。 */
export const DEFAULT_PAGE_SIZE = 20;
export const SEARCH_DEBOUNCE_MS = 250;
export const MAX_CASES_PER_SUITE = 200;
export const MAX_STEPS_PER_CASE = 100;
export const MAX_EXPORT_ROWS = 500;
export const MAX_SCRIPT_CASES = 50;
export const TRACE_CHUNK_BYTES = 512 * 1024;
