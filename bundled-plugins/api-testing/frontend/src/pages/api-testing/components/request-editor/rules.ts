/**
 * Pure helpers of the request editor: row normalization, submission collection and path-param
 * handling, ported line-by-line from the vanilla `ui/request-editor.js` (behavior source).
 * The React editor keeps the user's raw input in its controlled payload and hands the parent
 * these `collect*` helpers for the exact `getRequest()` / `getAssertions()` / `getExtracts()`
 * shapes the vanilla editor returned.
 */
import {
  ASSERT_SOURCES,
  BODY_TYPES,
  EXTRACT_SOURCES,
  HOOK_SQL_DEFAULT_TIMEOUT_MS,
  MAX_EXTRACTS,
  MAX_HOOK_CODE_CHARS,
  MAX_HOOK_COLUMN_VARS,
  MAX_HOOK_SQL_CHARS,
  MAX_HOOK_SQL_PARAMS,
  MAX_WAIT_MS,
  OPERATORS,
} from '../../../../constants';
import { uid } from '../../../../utils/format';
import type {
  Assertion,
  AuthType,
  BodyType,
  HookEntry,
  HookType,
  KvRow,
  PostOp,
  RequestAuth,
  RequestPayload,
  VariableExtract,
} from '../../../../types';
import { isAssertOp, isExtractOp } from '../../../../types';
import type { ApiDoc, ApiDocParam, ApiDocParamLocation } from './types';

export const RULE_VARIABLE_NAME = /^[A-Za-z_][A-Za-z0-9_.-]{0,63}$/;
export const PATH_PARAM_NAME = /^[A-Za-z_][A-Za-z0-9_.-]{0,63}$/;
export const PATH_PARAM_TOKEN = /\{([A-Za-z_][A-Za-z0-9_.-]*)\}/g;
export const HOOK_WAIT_MAX_MS = MAX_WAIT_MS;
export const HOOK_SCRIPT_MAX_CHARS = MAX_HOOK_CODE_CHARS;
export const HOOK_SQL_MAX_CHARS = MAX_HOOK_SQL_CHARS;
export const HOOK_COLUMN_VARS_MAX = MAX_HOOK_COLUMN_VARS;
export const HOOK_SQL_PARAMS_MAX = MAX_HOOK_SQL_PARAMS;
export { HOOK_SQL_DEFAULT_TIMEOUT_MS };
export const AUTH_TYPES: AuthType[] = ['none', 'bearer', 'basic', 'apikey'];

export function asText(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

export function ruleNeedsProperty(source: string): boolean {
  return source === 'json' || source === 'header' || source === 'variable';
}

export function ruleNeedsValue(operator: string): boolean {
  return operator !== 'exists' && operator !== 'notExists';
}

export function rulePropertyPlaceholder(source: string): string {
  return source === 'json' ? '$.data.id' : source === 'header' ? 'Content-Type' : source === 'variable' ? 'userStatus' : '';
}

export function isBlankExtract(x: VariableExtract): boolean {
  return !x.variable.trim() && !x.property.trim();
}

export function defaultAssertion(): Assertion {
  return { id: uid('as'), source: 'status', property: '', operator: 'eq', value: '200' };
}

/** 新建用例 / 场景 api 步骤默认带的统一后置操作（WHTEST-2124）：默认校验口径显式可见、可改可停。 */
export function defaultAssertionOp(): PostOp {
  return { ...defaultAssertion(), type: 'assert', enabled: true };
}

export function defaultExtract(): VariableExtract {
  return { id: uid('ex'), variable: '', source: 'json', property: '' };
}

export function operatorsOf(source: string): string[] {
  return OPERATORS[source] || [];
}

/** Page-side tolerant normalization of one assertion row (backend is strict). */
export function normalizeAssertion(raw: unknown): Assertion {
  const a = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const source = (ASSERT_SOURCES as readonly string[]).includes(asText(a.source))
    ? (a.source as Assertion['source'])
    : 'status';
  const operators = operatorsOf(source);
  const operator = operators.includes(asText(a.operator)) ? asText(a.operator) : (operators[0] ?? 'eq');
  return {
    id: asText(a.id) || uid('as'),
    source,
    property: asText(a.property),
    operator,
    value: asText(a.value),
  };
}

export function normalizeExtract(raw: unknown): VariableExtract {
  const x = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const source = (EXTRACT_SOURCES as readonly string[]).includes(asText(x.source))
    ? (x.source as VariableExtract['source'])
    : 'json';
  return {
    id: asText(x.id) || uid('ex'),
    variable: asText(x.variable),
    source,
    property: asText(x.property),
  };
}

export function normalizeAssertionList(raw: unknown): Assertion[] {
  return (Array.isArray(raw) ? raw : []).map(normalizeAssertion);
}

export function normalizeExtractList(raw: unknown): VariableExtract[] {
  return (Array.isArray(raw) ? raw : []).map(normalizeExtract);
}

/** Submission shape of assertions: trims, blanks disabled fields (vanilla `getAssertions`). */
export function collectAssertions(rows: Assertion[]): Assertion[] {
  return rows.map((a) => ({
    id: a.id || uid('as'),
    source: a.source,
    property: ruleNeedsProperty(a.source) ? a.property.trim() : '',
    operator: a.operator,
    value: ruleNeedsValue(a.operator) ? a.value : '',
  }));
}

/** Submission shape of extracts: blank rows drop, names trim (vanilla `getExtracts`). */
export function collectExtracts(rows: VariableExtract[]): VariableExtract[] {
  return rows
    .filter((x) => !isBlankExtract(x))
    .map((x) => ({
      id: x.id || uid('ex'),
      variable: x.variable.trim(),
      source: x.source,
      property: ruleNeedsProperty(x.source) ? x.property.trim() : '',
    }));
}

/* ---------- 统一后置操作（断言 / 提取与钩子同列，按顺序执行） ---------- */

/** Page-side normalization of one unified post-op row (backend is strict). */
export function normalizePostOps(raw: unknown): PostOp[] {
  const list = Array.isArray(raw) ? raw : [];
  return list
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => {
      const opType = asText(item.type);
      const enabled = item.enabled !== false;
      if (opType === 'assert') {
        const row = normalizeAssertion(item);
        return { ...row, type: 'assert' as const, enabled };
      }
      if (opType === 'extract') {
        const row = normalizeExtract(item);
        return { ...row, type: 'extract' as const, enabled, id: asText(item.id) || uid('op') };
      }
      // 钩子（未知类型按 setVar 落地，与旧口径一致）。id 必须唯一（WHTEST-2033）：
      // normalizeHooks 按行内下标生成 hk-0，逐行调用会让所有无 id 旧行同 id，
      // 编辑 / 删除按 id 命中多行。
      const hook = normalizeHooks([item])[0];
      return { ...hook, id: asText(item.id) || (hook.id === 'hk-0' ? uid('hk') : hook.id) };
    });
}

/** Submission shape of the unified post-op list (vanilla rules: blank extracts drop). */
export function collectPostOps(rows: PostOp[]): PostOp[] {
  const out: PostOp[] = [];
  for (const op of rows) {
    // 先取布尔再分支：早退的 narrow 会让后面 `op.enabled !== false` 变成无重叠比较（TS2367，1948）。
    const enabled = op.enabled !== false;
    if (!enabled) {
      // 停用的操作照常携带：内容原样落库、不校验也不执行——半填的停用行仍不阻塞保存
      // （WHTEST-1930），停用规则不再被保存整行静默删除（WHTEST-1945/1956，与同列钩子一致）。
      out.push(op);
      continue;
    }
    if (isAssertOp(op)) {
      out.push({
        ...op,
        enabled,
        property: ruleNeedsProperty(op.source) ? op.property.trim() : '',
        value: ruleNeedsValue(op.operator) ? op.value : '',
      });
    } else if (isExtractOp(op)) {
      if (isBlankExtract(op)) continue;
      out.push({
        ...op,
        enabled,
        variable: op.variable.trim(),
        property: ruleNeedsProperty(op.source) ? op.property.trim() : '',
      });
    } else {
      const collected = collectHooks([op]);
      if (collected.length) out.push(collected[0]);
    }
  }
  return out;
}

/** Assertion / extract ops of the list, in list order (compat helpers for AI / derived views). */
export function assertionsOfOps(rows: PostOp[]): Assertion[] {
  // enabled 随行走（WHTEST-1965）：镜像数组剥掉 enabled，保存回程会把停用规则改回启用。
  return rows.filter(isAssertOp).map(({ type: _type, ...row }) => row);
}

export function extractsOfOps(rows: PostOp[]): VariableExtract[] {
  // id 保留（VariableExtract 必有）：后端提取列的校验只读 variable / source / property。
  return rows.filter(isExtractOp).map(({ type: _type, ...row }) => row);
}

/** 扫描统一后置操作：返回第一条不合法的种类与下标（提示文案由调用方按语言映射）。 */
export type PostOpIssue = 'assertProperty' | 'extractVariable' | 'extractProperty';

export function validatePostOps(rows: PostOp[]): { issue: PostOpIssue; index: number } | null {
  for (let index = 0; index < rows.length; index += 1) {
    const op = rows[index];
    if (op.enabled === false) continue;
    if (isAssertOp(op)) {
      if (ruleNeedsProperty(op.source) && !op.property.trim()) {
        return { issue: 'assertProperty', index };
      }
    } else if (isExtractOp(op)) {
      if (isBlankExtract(op)) continue; // 空白提取行由提交时静默丢弃，不拦保存 / 发送（WHTEST-2013）
      if (!RULE_VARIABLE_NAME.test(op.variable.trim())) {
        return { issue: 'extractVariable', index };
      }
      if (ruleNeedsProperty(op.source) && !op.property.trim()) {
        return { issue: 'extractProperty', index };
      }
    }
  }
  return null;
}

/** Page-side hook normalization: reads setVar / wait / script / sql (vanilla `normalizeHooks`). */
export function normalizeHooks(raw: unknown): HookEntry[] {
  const list = Array.isArray(raw) ? raw : [];
  return list
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item, i) => {
      const rawType = asText(item.type);
      const type: HookType =
        rawType === 'wait' || rawType === 'script' || rawType === 'sql' ? rawType : 'setVar';
      const ms = Math.floor(Number(item.ms));
      const timeoutMs = Math.floor(Number(item.timeoutMs));
      const columns = Array.isArray(item.columnVariables) ? item.columnVariables : [];
      return {
        id: asText(item.id) || `hk-${i}`,
        type,
        enabled: item.enabled !== false,
        name: asText(item.name),
        value: asText(item.value),
        ms: type === 'wait' && Number.isFinite(ms) && ms > 0 ? Math.min(ms, HOOK_WAIT_MAX_MS) : HOOK_WAIT_MAX_MS / 10,
        code: asText(item.code).slice(0, HOOK_SCRIPT_MAX_CHARS),
        sql: type === 'sql' ? asText(item.sql).slice(0, HOOK_SQL_MAX_CHARS) : '',
        params:
          type === 'sql'
            ? (Array.isArray(item.params) ? item.params : [])
                .slice(0, HOOK_SQL_PARAMS_MAX)
                .map((p) => asText(p))
            : [],
        timeoutMs:
          type === 'sql' && Number.isFinite(timeoutMs) && timeoutMs > 0
            ? Math.min(Math.max(timeoutMs, 1000), HOOK_WAIT_MAX_MS)
            : HOOK_SQL_DEFAULT_TIMEOUT_MS,
        resultVariable: type === 'sql' ? asText(item.resultVariable) : '',
        columnVariables:
          type === 'sql'
            ? columns
                .slice(0, HOOK_COLUMN_VARS_MAX)
                .filter((c): c is Record<string, unknown> => Boolean(c) && typeof c === 'object')
                .map((c) => ({ column: asText(c.column), name: asText(c.name) }))
            : [],
      };
    });
}

export function defaultHook(type: HookType): HookEntry {
  return {
    id: uid('hk'),
    type,
    enabled: true,
    name: '',
    value: '',
    ms: HOOK_WAIT_MAX_MS / 10,
    code: '',
    sql: '',
    params: [],
    timeoutMs: HOOK_SQL_DEFAULT_TIMEOUT_MS,
    resultVariable: '',
    columnVariables: [],
  };
}

/** Submission shape of hooks: setVar needs a name, wait clamps 1..60000, sql needs a statement. */
export function collectHooks(rows: HookEntry[]): HookEntry[] {
  return rows
    .filter((hook) => {
      if (hook.type === 'wait' || hook.type === 'script') return true;
      if (hook.type === 'sql') return asText(hook.sql).trim() !== '';
      return asText(hook.name).trim() !== '';
    })
    .map((hook) => {
      if (hook.type === 'wait') {
        return {
          id: hook.id,
          type: 'wait' as const,
          enabled: hook.enabled !== false,
          ms: Math.min(Math.max(Math.floor(Number(hook.ms)) || 1, 1), HOOK_WAIT_MAX_MS),
        };
      }
      if (hook.type === 'script') {
        return {
          id: hook.id,
          type: 'script' as const,
          enabled: hook.enabled !== false,
          code: asText(hook.code).slice(0, HOOK_SCRIPT_MAX_CHARS),
        };
      }
      if (hook.type === 'sql') {
        const timeout = Math.floor(Number(hook.timeoutMs));
        return {
          id: hook.id,
          type: 'sql' as const,
          enabled: hook.enabled !== false,
          sql: asText(hook.sql).slice(0, HOOK_SQL_MAX_CHARS),
          params: (hook.params || [])
            .map((p) => asText(p))
            .slice(0, HOOK_SQL_PARAMS_MAX),
          // 与 wait 毫秒同口径：钳到合法区间而不是静默换默认值（WHTEST-1698）。
          timeoutMs:
            Number.isFinite(timeout) && timeout > 0
              ? Math.min(Math.max(timeout, 1000), HOOK_WAIT_MAX_MS)
              : HOOK_SQL_DEFAULT_TIMEOUT_MS,
          resultVariable: asText(hook.resultVariable).trim(),
          columnVariables: (hook.columnVariables || [])
            .filter((c) => asText(c.column).trim() !== '' && asText(c.name).trim() !== '')
            .slice(0, HOOK_COLUMN_VARS_MAX)
            .map((c) => ({ column: asText(c.column).trim(), name: asText(c.name).trim() })),
        };
      }
      return {
        id: hook.id,
        type: 'setVar' as const,
        enabled: hook.enabled !== false,
        name: asText(hook.name).trim(),
        value: asText(hook.value),
      };
    });
}

/** Auth normalization aligned with the backend `normalize_auth` (vanilla `normalizeAuth`). */
export function normalizeAuth(raw: unknown): RequestAuth {
  const src = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const type: AuthType = AUTH_TYPES.includes(src.type as AuthType) ? (src.type as AuthType) : 'none';
  return {
    type,
    token: asText(src.token),
    username: asText(src.username),
    password: asText(src.password),
    key: asText(src.key) || 'X-API-Key',
    value: asText(src.value),
    in: src.in === 'query' ? 'query' : 'header',
  };
}

/** Submission shape of auth per type (vanilla `collectAuth`). */
export function collectAuth(auth: RequestAuth): RequestAuth {
  if (auth.type === 'bearer') return { type: 'bearer', token: asText(auth.token) };
  if (auth.type === 'basic') {
    return { type: 'basic', username: asText(auth.username), password: asText(auth.password) };
  }
  if (auth.type === 'apikey') {
    return {
      type: 'apikey',
      key: asText(auth.key).trim() || 'X-API-Key',
      value: asText(auth.value),
      in: auth.in === 'query' ? 'query' : 'header',
    };
  }
  return { type: 'none' };
}

/** Request normalization into the editor's data shape (vanilla `normalizeRequest`). */
export function normalizePayload(raw: unknown): RequestPayload {
  const src = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const bodyRaw = BODY_TYPES.includes(src.bodyType as BodyType)
    ? (src.bodyType as BodyType)
    : asText(src.body).trim()
      ? 'json'
      : 'none';
  const bodyType: BodyType = bodyRaw;
  // bodyType 只决定请求是否携带请求体；草稿 / 已保存的请求体原样读回，切回 json 时内容不丢（WHTEST-2120）。
  const body = asText(src.body ?? '');
  return {
    method: (asText(src.method).toUpperCase() || 'GET') as RequestPayload['method'],
    path: asText(src.path),
    contentType: asText(src.contentType || ''),
    query: normalizePairs(src.query),
    headers: normalizePairs(src.headers),
    pathParams: normalizePathParams(src.pathParams),
    auth: normalizeAuth(src.auth),
    bodyType,
    body,
    pre: normalizeHooks(src.pre),
    post: normalizePostOps(src.post),
  };
}

/** Query / header rows: reads `key ?? name`, trims the key (vanilla `toPairs`). */
function normalizePairs(raw: unknown): KvRow[] {
  const list = Array.isArray(raw) ? raw : [];
  return list
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      id: asText(item.id) || uid('kv'),
      key: asText(item.key ?? item.name).trim(),
      value: asText(item.value ?? ''),
      enabled: item.enabled !== false,
    }));
}

function normalizePathParams(raw: unknown): RequestPayload['pathParams'] {
  const list = Array.isArray(raw) ? raw : [];
  return list
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      name: asText(item.name ?? item.key).trim(),
      value: asText(item.value ?? ''),
    }));
}

export function emptyRequest(): RequestPayload {
  return {
    method: 'GET',
    path: '',
    contentType: '',
    query: [],
    headers: [],
    pathParams: [],
    auth: { type: 'none' },
    bodyType: 'none',
    body: '',
    pre: [],
    post: [],
  };
}

/** Submission shape of the whole request (vanilla `getRequest`). */
export function collectRequest(payload: RequestPayload): RequestPayload {
  return {
    method: payload.method,
    path: payload.path.trim(),
    // 与 body 同理：none 期间也原样保存 contentType，切回 json 时类型与内容都在（WHTEST-2120）。
    contentType: asText(payload.contentType).trim(),
    query: collectKvRows(payload.query, true, false),
    headers: collectKvRows(payload.headers, true, false),
    pathParams: payload.pathParams
      .filter((row) => row.name.trim() !== '')
      .map((row) => ({ name: row.name.trim(), value: row.value })),
    auth: collectAuth(payload.auth),
    bodyType: payload.bodyType,
    body: payload.body,
    pre: collectHooks(payload.pre),
    post: collectPostOps(payload.post),
  };
}

/** Form-body rows out of the stored body text (vanilla `parseForm`). */
export function parseForm(text: unknown): KvRow[] {
  const raw = asText(text).trim();
  if (!raw) return [];
  if (raw.startsWith('{')) {
    let loaded: unknown;
    try {
      loaded = JSON.parse(raw) as unknown;
    } catch {
      return [];
    }
    if (!loaded || typeof loaded !== 'object' || Array.isArray(loaded)) return [];
    return Object.entries(loaded as Record<string, unknown>).map(([key, value]) => ({
      id: uid('kv'),
      key,
      value: asText(value),
      enabled: true,
    }));
  }
  return raw.split('&').map((pair) => {
    const idx = pair.indexOf('=');
    return {
      id: uid('kv'),
      key: idx < 0 ? pair : pair.slice(0, idx),
      value: idx < 0 ? '' : pair.slice(idx + 1),
      enabled: true,
    };
  });
}

/** Form body text out of the rows (vanilla `serializeForm`). */
export function serializeForm(rows: KvRow[]): string {
  const out: Record<string, string> = {};
  for (const entry of rows) {
    const key = entry.key.trim();
    if (key) out[key] = entry.value;
  }
  return JSON.stringify(out);
}

/** Submission shape of kv rows: entries with a non-blank key only (vanilla `KvTable.collect`). */
export function collectKvRows(rows: KvRow[], enabledToggle: boolean, secretToggle: boolean): KvRow[] {
  return rows
    .filter((entry) => entry.key.trim() !== '')
    .map((entry) => {
      const out: KvRow = { id: entry.id, key: entry.key.trim(), value: entry.value, enabled: entry.enabled !== false };
      if (enabledToggle) out.enabled = entry.enabled !== false;
      if (secretToggle) out.secret = Boolean(entry.secret);
      return out;
    });
}

/** `{name}` tokens of a path, `{{variable}}` templates excluded (vanilla `pathParamNames`). */
export function pathParamNames(path: string): string[] {
  const cleaned = path.replace(/\{\{[^{}]*\}\}/g, '');
  const names: string[] = [];
  PATH_PARAM_TOKEN.lastIndex = 0;
  let match = PATH_PARAM_TOKEN.exec(cleaned);
  while (match !== null) {
    if (!names.includes(match[1])) names.push(match[1]);
    match = PATH_PARAM_TOKEN.exec(cleaned);
  }
  return names;
}

/**
 * Aligns path rows with the `{name}` tokens of the path: keeps existing values, and with
 * `fillExample` pre-fills empty values from the API doc examples (vanilla `syncPathParams`).
 */
export function syncPathParams(
  path: string,
  rows: RequestPayload['pathParams'],
  doc: ApiDoc | null | undefined,
  { fillExample = false } = {},
): RequestPayload['pathParams'] {
  const names = pathParamNames(path);
  const existing = new Map<string, RequestPayload['pathParams'][number]>();
  for (const row of rows) {
    if (row && row.name && !existing.has(row.name)) existing.set(row.name, row);
  }
  const next = names.map((name) => {
    const row = existing.get(name);
    if (row) {
      if (fillExample && !row.value.trim()) {
        const param = findDocParam(doc, 'path', { name });
        if (param && asText(param.example) !== '') return { ...row, value: asText(param.example) };
      }
      return row;
    }
    const param = findDocParam(doc, 'path', { name });
    return {
      name,
      value: fillExample && param ? asText(param.example) : '',
    };
  });
  return next;
}

/** The doc param matching a row by location + name (case-insensitive; vanilla `findDocParam`). */
export function findDocParam(
  doc: ApiDoc | null | undefined,
  location: ApiDocParamLocation,
  entry: { key?: string; name?: string } | null | undefined,
): ApiDocParam | null {
  const want = asText(entry && (entry.key ?? entry.name)).trim().toLowerCase();
  const params = doc && Array.isArray(doc.params) ? doc.params : [];
  if (!want) return null;
  return (
    params.find(
      (param) =>
        param &&
        asText(param.in) === location &&
        asText(param.name).trim().toLowerCase() === want,
    ) || null
  );
}

/** The note shown under a kv row / path row: type · required · description. */
export interface KvDocNote {
  type: string;
  description: string;
  required: boolean;
}

export function docNoteOf(doc: ApiDocParam | null): KvDocNote | null {
  if (!doc || typeof doc !== 'object') return null;
  const type = asText(doc.type).trim();
  const description = asText(doc.description).trim();
  if (!type && !description && !doc.required) return null;
  return { type, description, required: Boolean(doc.required) };
}
