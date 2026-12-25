/**
 * The request editor: method + URL bar (with the page-supplied Send action), Ant Design
 * Segmented section switcher (Headers / 参数（Path 参数 + Query 参数）/ Body / 认证 / 前置 / 后置 / 文档),
 * and the controls for each section. Fully controlled: the payload lives in the parent,
 * `onChange` receives the raw in-progress payload and `collectRequest` produces the submission
 * shape. 后置操作是统一列表（Apifox 形态）：断言 / 变量提取与钩子（wait / script / sql）
 * 同列，添加时选类型，执行按列表顺序；断言 / 提取不再有独立页签。设置变量（setVar）已下线，
 * 仅回显存量行。The docs tab edits the API
 * document in place via `onDocChange`; the parent owns debounced saving. Imperative parity with
 * the vanilla editor API (validateRules / isBodyValid / focusPath / flagPathInvalid / focusBody /
 * switchSubtab) is exposed through `ref` (`RequestEditorHandle`).
 */
import React, { forwardRef, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Dropdown, Input, Segmented, Select } from 'antd';
import type { InputRef, MenuProps } from 'antd';
import { Plus, X } from 'lucide-react';
import { useHost } from '../../../../hooks/useHost';
import { getCopy } from '../../../../i18n';
import type { Copy } from '../../../../i18n/copy';
import { AppIcon } from '../../../../components/icon/AppIcon';
import {
  BODY_TYPES,
  DEFAULT_CONTENT_TYPES,
  HOOK_LIMIT,
  MAX_ASSERTIONS,
  MAX_EXTRACTS,
  MAX_POST_OPS_TOTAL,
  METHODS,
} from '../../../../constants';
import { parseJson } from '../../../../utils/format';
import type {
  AuthType,
  BodyType,
  HookEntry,
  HookType,
  HttpMethod,
  KvRow,
  MultipartField,
  PostOp,
  RequestPayload,
} from '../../../../types';
import { isAssertOp, isExtractOp } from '../../../../types';
import { KvNote, KvTable, kvDocResolver } from './KvTable';
import { MultipartTable } from './MultipartTable';
import { parseMultipart, serializeMultipart } from './multipart';
import { AssertionRowEditor, ExtractRowEditor } from './RuleTables';
import {
  HOOK_COLUMN_VARS_MAX,
  HOOK_SCRIPT_MAX_CHARS,
  HOOK_SQL_DEFAULT_TIMEOUT_MS,
  HOOK_SQL_MAX_CHARS,
  HOOK_SQL_PARAMS_MAX,
  HOOK_WAIT_MAX_MS,
  PATH_PARAM_NAME,
  asText,
  defaultAssertion,
  defaultExtract,
  defaultHook,
  docNoteOf,
  findDocParam,
  parseForm,
  serializeForm,
  syncPathParams,
  validatePostOps,
} from './rules';
import type { ApiDoc, ApiDocBodyField, ApiDocParam, ApiDocParamLocation } from './types';
import { buildBodyExampleJson } from '../apiModelRefs';
import type { ApiModelBrief, ApiModelRow } from '../apiModelRefs';

export type EditorSubtab =
  | 'headers'
  | 'params'
  | 'body'
  | 'auth'
  | 'pre'
  | 'post'
  | 'docs';

export interface RequestEditorProps {
  /** Controlled payload: the raw, in-progress request (not the collected submission shape). */
  value: RequestPayload;
  onChange: (next: RequestPayload) => void;
  /** API-definition document; feeds the kv notes, the body-field table and the docs tab. */
  docs?: ApiDoc | null;
  /** Shows the docs tab and allows in-place editing. */
  docEditable?: boolean;
  /** In-place doc edits (parent debounces and saves; empty bodyExample passes through as ''). */
  onDocChange?: (docs: ApiDoc) => void;
  /** 统一后置操作列表（断言 / 提取与钩子同列），独立于 `value` 由父层持有（与断言一致）。 */
  postOps?: PostOp[];
  onPostOpsChange?: (next: PostOp[]) => void;
  disabled?: boolean;
  /** Read-only environment URL shown before the path; hidden while the path is a full URL. */
  urlPrefix?: string;
  /** Path placeholder (differs with / without a selected environment). */
  pathPlaceholder?: string;
  /** Trailing action in the URL bar (usually the primary Send button). */
  urlActions?: React.ReactNode;
  /** 版本内的数据模型（docs 字段类型下拉的「数据模型」分组，选中即引用）。 */
  models?: ApiModelBrief[];
  /** 引用模型的字段表（models/expand 取回）：请求体示例按它装配（含引用展开）。 */
  modelMap?: Record<string, ApiModelRow>;
}

export interface RequestEditorHandle {
  /** '' when the rules are valid; otherwise the message, with the bad row focused. */
  validateRules: () => string;
  /** json body must be blank or valid JSON. */
  isBodyValid: () => boolean;
  switchSubtab: (name: EditorSubtab) => void;
  focusPath: () => void;
  flagPathInvalid: () => void;
  /** Switches to Body and puts the caret into the request body (json / raw). */
  focusBody: () => void;
}

const SUB_LABEL_KEYS: Array<[EditorSubtab, keyof Pick<Copy, 'colHeadersTab' | 'colParams' | 'colBody' | 'authTab' | 'colPreHooks' | 'colPostHooks' | 'docsTab'>]> = [
  ['headers', 'colHeadersTab'],
  ['params', 'colParams'],
  ['body', 'colBody'],
  ['auth', 'authTab'],
  ['pre', 'colPreHooks'],
  ['post', 'colPostHooks'],
  ['docs', 'docsTab'],
];

const PARAM_LOCS: ApiDocParamLocation[] = ['query', 'path', 'header'];

// 文档页签的参数 / 字段类型下拉词表（对齐 Apifox：JSON 类型 + file）。导入的存量值可能不在词表里
// （如 string(date-time)、array<Tag>）：当前值不在词表时作为额外选项回显，保证存量可读（WHTEST-2095）。
const DOC_FIELD_TYPES: readonly string[] = ['string', 'integer', 'boolean', 'number', 'array', 'object', 'file'];

function docTypeOptions(current: string): Array<{ value: string; label: string }> {
  const options = DOC_FIELD_TYPES.map((type) => ({ value: type, label: type }));
  if (current && !DOC_FIELD_TYPES.includes(current)) options.push({ value: current, label: current });
  return options;
}

type DocTypeSelectOption =
  | { value: string; label: string }
  | { label: string; options: Array<{ value: string; label: string }> };

/**
 * 字段行的类型下拉：基础类型 + 「数据模型」分组（选中即引用——type 固定 object、modelId 指向模型）。
 * 存量内联类型不在词表时作为额外选项回显（WHTEST-2095 同款）；引用行所选模型不在版本列表里
 * （列表加载失败 / 超页）时以 id 兜底回显，保证行可读、可改回基础类型。
 */
function docFieldTypeOptions(
  current: string,
  modelId: string,
  models: ApiModelBrief[] | undefined,
  groupLabel: string,
): DocTypeSelectOption[] {
  const options: DocTypeSelectOption[] = DOC_FIELD_TYPES.map((type) => ({ value: type, label: type }));
  if (current && !DOC_FIELD_TYPES.includes(current) && !modelId) {
    options.push({ value: current, label: current });
  }
  const list = models ?? [];
  if (list.length || modelId) {
    const group: Array<{ value: string; label: string }> = list.map((m) => ({ value: m.id, label: m.name || m.id }));
    if (modelId && !list.some((m) => m.id === modelId)) group.push({ value: modelId, label: modelId });
    options.push({ label: groupLabel, options: group });
  }
  return options;
}

function methodKind(method: string): string {
  const m = asText(method).toLowerCase();
  return /^[a-z]+$/.test(m) ? m : 'other';
}

function samePathParams(
  a: RequestPayload['pathParams'],
  b: RequestPayload['pathParams'],
): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  return a.every((row, i) => row.name === b[i].name && row.value === b[i].value);
}

type DocDraftRow = Record<string, unknown>;

const AUTH_SEGMENTS: Array<[AuthType, 'authNone' | 'authBearer' | 'authBasic' | 'authApiKey']> = [
  ['none', 'authNone'],
  ['bearer', 'authBearer'],
  ['basic', 'authBasic'],
  ['apikey', 'authApiKey'],
];

export const RequestEditor = forwardRef<RequestEditorHandle, RequestEditorProps>(function RequestEditor(
  {
    value,
    onChange,
    docs = null,
    docEditable = false,
    onDocChange,
    postOps,
    onPostOpsChange,
    disabled = false,
    urlPrefix = '',
    pathPlaceholder,
    urlActions,
    models,
    modelMap,
  },
  ref,
) {
  const host = useHost();
  const t = getCopy(host.lang);
  const { message } = AntdApp.useApp();

  const opRows = useMemo(() => postOps ?? [], [postOps]);

  const [active, setActive] = useState<EditorSubtab>('params');
  const [pathInvalid, setPathInvalid] = useState(false);
  const [pathKeyDraft, setPathKeyDraft] = useState<{ idx: number; value: string } | null>(null);
  const [formRows, setFormRows] = useState<KvRow[]>([]);
  const formBodyRef = useRef('');
  const [mpRows, setMpRows] = useState<MultipartField[]>([]);
  const mpBodyRef = useRef('');
  const [docsDraft, setDocsDraft] = useState<ApiDoc | null>(docs);
  const docsSig = docs ? JSON.stringify([docs.summary, docs.description, docs.contentType, docs.bodyExample, docs.params, docs.bodyFields]) : '';
  const docsDraftSigRef = useRef('');
  const [pendingFocus, setPendingFocus] = useState<
    { pane: EditorSubtab; kind: 'last-hook' | 'last-rule' | 'textarea' } | { pane: EditorSubtab; kind: 'issue'; index: number; field: 'variable' | 'property' } | null
  >(null);

  const rootRef = useRef<HTMLDivElement | null>(null);
  const pathRef = useRef<InputRef | null>(null);
  const bodyRef = useRef<React.ComponentRef<typeof Input.TextArea> | null>(null);
  const preHostRef = useRef<HTMLDivElement | null>(null);
  const postHostRef = useRef<HTMLDivElement | null>(null);

  const docsAvailable = Boolean(docsDraft && docEditable && onDocChange);
  const activeTab: EditorSubtab = active === 'docs' && !docsAvailable ? 'params' : active;

  const emit = (patch: Partial<RequestPayload>) => onChange({ ...value, ...patch });

  /* ---------- focus hand-off (vanilla AT.focusEl after render) ---------- */

  useLayoutEffect(() => {
    if (!pendingFocus) return;
    setPendingFocus(null);
    if (activeTab !== pendingFocus.pane) return;
    const hostEl =
      pendingFocus.pane === 'pre'
        ? preHostRef.current
        : pendingFocus.pane === 'post'
          ? postHostRef.current
          : rootRef.current;
    if (!hostEl) return;
    let targets: NodeListOf<HTMLElement> | undefined;
    if (pendingFocus.kind === 'last-hook') {
      targets = hostEl.querySelectorAll('.at-hook-card [data-f="name"], .at-hook-card [data-f="code"]');
    } else if (pendingFocus.kind === 'last-rule') {
      targets = hostEl.querySelectorAll(
        '.at-rule-row [data-f="variable"], .at-rule-row [data-f="property"]:not(:disabled), .at-rule-row [data-f="value"]',
      );
    } else if (pendingFocus.kind === 'issue') {
      const el = hostEl.querySelector(
        `.at-rule-row[data-idx="${pendingFocus.index}"] [data-f="${pendingFocus.field}"]`,
      );
      (el as HTMLElement | null)?.focus();
      return;
    } else {
      targets = rootRef.current?.querySelectorAll('.at-code-input[data-f="body"]') ?? undefined;
    }
    if (targets && targets.length) targets[targets.length - 1].focus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingFocus, activeTab]);

  /* ---------- path params ---------- */

  const pathSeenRef = useRef(value.path);
  useEffect(() => {
    if (pathSeenRef.current === value.path) return;
    pathSeenRef.current = value.path;
    const synced = syncPathParams(value.path, value.pathParams, docsDraft, { fillExample: true });
    if (!samePathParams(synced, value.pathParams)) emit({ pathParams: synced });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value.path, value.pathParams, docsDraft]);

  useEffect(() => {
    const synced = syncPathParams(value.path, value.pathParams, docsDraft);
    if (!samePathParams(synced, value.pathParams)) emit({ pathParams: synced });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [docsSig]);

  const renamePathParamCommit = (idx: number, committed: string) => {
    setPathKeyDraft(null);
    const row = value.pathParams[idx];
    if (!row) return;
    const newKey = committed.trim();
    if (newKey === row.name) return;
    if (!PATH_PARAM_NAME.test(newKey) || value.pathParams.some((other, i) => i !== idx && other.name === newKey)) {
      message.error(t.pathParamKeyInvalid);
      return;
    }
    const nextPath = value.path.split(`{${row.name}}`).join(`{${newKey}}`);
    pathSeenRef.current = nextPath;
    const rows = value.pathParams.map((r, i) => (i === idx ? { ...r, name: newKey } : r));
    emit({ path: nextPath, pathParams: syncPathParams(nextPath, rows, docsDraft) });
    setPathInvalid(false);
  };

  const removePathParam = (idx: number) => {
    const row = value.pathParams[idx];
    if (!row) return;
    const nextPath = value.path.split(`{${row.name}}`).join('');
    pathSeenRef.current = nextPath;
    const rows = value.pathParams.filter((_, i) => i !== idx);
    emit({ path: nextPath, pathParams: syncPathParams(nextPath, rows, docsDraft) });
    setPathInvalid(false);
  };

  /* ---------- body ---------- */

  useEffect(() => {
    if (value.bodyType !== 'form') return;
    if (value.body === formBodyRef.current) return;
    setFormRows(parseForm(value.body));
    formBodyRef.current = value.body;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value.body, value.bodyType]);

  const bodyInvalid = value.bodyType === 'json' && value.body.trim() !== '' && parseJson(value.body) === undefined;

  useEffect(() => {
    if (value.bodyType !== 'multipart') return;
    if (value.body === mpBodyRef.current) return;
    setMpRows(parseMultipart(value.body));
    mpBodyRef.current = value.body;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value.body, value.bodyType]);

  const setBodyType = (type: BodyType) => {
    if (!BODY_TYPES.includes(type) || type === value.bodyType) return;
    if (type === 'form') {
      const rows = parseForm(value.body);
      setFormRows(rows);
      formBodyRef.current = value.body;
    }
    if (type === 'multipart') {
      setMpRows(parseMultipart(value.body));
      mpBodyRef.current = value.body;
    }
    // 切到 none 只表示本次请求不发送请求体，草稿里的 body / contentType 原样保留：
    // 来回切换 none / json 不能丢掉已填写的请求体内容（WHTEST-2120）。
    emit({ bodyType: type });
  };

  const beautify = () => {
    const loaded = parseJson(value.body);
    if (loaded === undefined) return;
    emit({ body: JSON.stringify(loaded, null, 2) });
  };

  const onFormRowsChange = (rows: KvRow[]) => {
    setFormRows(rows);
    const body = serializeForm(rows);
    formBodyRef.current = body;
    emit({ body });
  };

  const onMpRowsChange = (rows: MultipartField[]) => {
    setMpRows(rows);
    const body = serializeMultipart(rows);
    mpBodyRef.current = body;
    emit({ body });
  };

  /* ---------- hooks ---------- */

  const hooksOf = (kind: 'pre'): HookEntry[] => value.pre;
  const emitHooks = (kind: 'pre', rows: HookEntry[]) => emit({ pre: rows });

  const addHook = (kind: 'pre') => {
    const rows = hooksOf(kind);
    if (rows.length >= HOOK_LIMIT) {
      message.warning(t.hookLimit(HOOK_LIMIT));
      return;
    }
    // 设置变量（setVar）已下线：新钩子默认脚本。
    emitHooks(kind, [...rows, defaultHook('script')]);
    setPendingFocus({ pane: kind, kind: 'last-hook' });
  };

  const patchHook = (kind: 'pre', id: string, patch: Partial<HookEntry>) => {
    const rows = hooksOf(kind).map((hook) => (hook.id === id ? { ...hook, ...patch } : hook));
    emitHooks(kind, rows);
  };

  const switchHookType = (kind: 'pre', idx: number, type: HookType) => {
    const rows = hooksOf(kind);
    const hook = rows[idx];
    if (!hook || hook.type === type) return;
    const next = rows.map((r, i) => (i === idx ? { ...defaultHook(type), enabled: hook.enabled, id: hook.id } : r));
    emitHooks(kind, next);
  };

  const renderHookRow =
    (kind: 'pre') =>
    (hook: HookEntry, idx: number, target?: { onPatch: (id: string, patch: Partial<HookEntry>) => void; onType: (idx: number, type: HookType) => void; onRemove: (id: string) => void }) => {
    const rawType = hook.type;
    const type: HookType =
      rawType === 'wait' || rawType === 'script' || rawType === 'sql' ? rawType : 'setVar';
    const off = disabled || hook.enabled === false;
    const patch = (p: Partial<HookEntry>) => (target ? target.onPatch(hook.id, p) : patchHook(kind, hook.id, p));
    const remove = () => (target ? target.onRemove(hook.id) : emitHooks(kind, hooksOf(kind).filter((r) => r.id !== hook.id)));
    // 设置变量（setVar）已从编辑器下线：只回显存量行，不再作为新建 / 改类型的可选项。
    const hookTypeOptions = [
      ...(type === 'setVar' ? [{ value: 'setVar', label: t.hookTypeVar, disabled: true }] : []),
      { value: 'wait', label: t.hookTypeWait },
      { value: 'script', label: t.hookTypeScript },
      { value: 'sql', label: t.hookTypeSql },
    ];
    const toggle = (
      <Checkbox
        className="at-hook-toggle"
        checked={hook.enabled !== false}
        aria-label={t.toggleEnabledTitle}
        title={t.toggleEnabledTitle}
        disabled={disabled}
        onChange={(e) => patch({ enabled: e.target.checked })}
      />
    );
    const typeSelect = (
      <Select
        value={type}
        options={hookTypeOptions}
        aria-label={t.colHookType}
        disabled={disabled}
        onChange={(next) => (target ? target.onType(idx, next as HookType) : switchHookType(kind, idx, next as HookType))}
      />
    );
    const delBtn = (
      <Button
        variant="text"
        color="danger"
        className="at-kv-del"
        icon={<AppIcon icon={X} size={14} />}
        title={t.actionRemove}
        aria-label={t.actionRemove}
        disabled={disabled}
        onClick={remove}
      />
    );

    if (type === 'sql') {
      const columns = hook.columnVariables || [];
      const patchColumn = (ci: number, field: 'column' | 'name') => (e: React.ChangeEvent<HTMLInputElement>) => {
        const next = columns.map((col, i) => (i === ci ? { ...col, [field]: e.target.value } : col));
        patch({ columnVariables: next });
      };
      return (
        <div key={hook.id} className="at-hook-card" data-idx={idx}>
          <div className="at-hook-row at-hook-row--head">
            {toggle}
            {typeSelect}
            <span className="at-hint at-hook-script-hint">{t.hookSqlHint}</span>
            {delBtn}
          </div>
          <Input.TextArea
            className="at-hook-code"
            name="sql"
            data-f="sql"
            rows={4}
            spellCheck={false}
            autoComplete="off"
            maxLength={HOOK_SQL_MAX_CHARS}
            placeholder={t.hookSqlPlaceholder}
            aria-label={t.colHookSql}
            disabled={off}
            value={hook.sql || ''}
            onChange={(e) => patch({ sql: e.target.value })}
          />
          <div className="at-hook-sql-columns">
            <div className="at-hook-sql-columns-head">
              <span className="at-hook-sql-label">{t.hookParamsTitle}</span>
              <Button
                variant="text"
                color="default"
                disabled={off || (hook.params || []).length >= HOOK_SQL_PARAMS_MAX}
                onClick={() => patch({ params: [...(hook.params || []), ''] })}
              >
                {t.hookParamAdd}
              </Button>
            </div>
            {(hook.params || []).map((paramValue, pi) => (
              <div className="at-hook-sql-param-row" key={pi}>
                <span className="at-hook-sql-label at-mono">?</span>
                <Input
                  className="at-mono"
                  name={`param-${pi}`}
                  data-f={`param-${pi}`}
                  value={paramValue}
                  placeholder="{{userId}}"
                  aria-label={t.colHookParam}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={off}
                  onChange={(e) =>
                    patch({ params: (hook.params || []).map((p, i) => (i === pi ? e.target.value : p)) })
                  }
                />
                <Button
                  variant="text"
                  color="danger"
                  className="at-kv-del"
                  icon={<AppIcon icon={X} size={14} />}
                  title={t.actionRemove}
                  aria-label={t.actionRemove}
                  disabled={off}
                  onClick={() => patch({ params: (hook.params || []).filter((_, i) => i !== pi) })}
                />
              </div>
            ))}
            {!(hook.params || []).length ? <span className="at-hint at-hook-sql-empty">{t.hookParamsEmpty}</span> : null}
          </div>
          <div className="at-hook-sql-config">
            <label className="at-hook-sql-field">
              <span className="at-hook-sql-label">{t.colHookTimeout}</span>
              <Input
                className="at-num"
                type="number"
                min={1000}
                max={HOOK_WAIT_MAX_MS}
                step={500}
                name="timeoutMs"
                data-f="timeoutMs"
                value={String(Math.floor(Number(hook.timeoutMs)) || '')}
                placeholder={String(HOOK_SQL_DEFAULT_TIMEOUT_MS)}
                aria-label={t.colHookTimeout}
                disabled={off}
                onChange={(e) => {
                  const timeout = Math.floor(Number(e.target.value));
                  if (Number.isFinite(timeout) && timeout > 0) patch({ timeoutMs: Math.min(timeout, HOOK_WAIT_MAX_MS) });
                }}
              />
            </label>
            <label className="at-hook-sql-field">
              <span className="at-hook-sql-label">{t.colHookResultVar}</span>
              <Input
                className="at-mono"
                name="resultVariable"
                data-f="resultVariable"
                value={hook.resultVariable || ''}
                placeholder="dbResult"
                aria-label={t.colHookResultVar}
                spellCheck={false}
                autoComplete="off"
                disabled={off}
                onChange={(e) => patch({ resultVariable: e.target.value })}
              />
            </label>
          </div>
          <div className="at-hook-sql-columns">
            <div className="at-hook-sql-columns-head">
              <span className="at-hook-sql-label">{t.hookColumnVarsTitle}</span>
              <Button
                variant="text"
                color="default"
                disabled={off || columns.length >= HOOK_COLUMN_VARS_MAX}
                onClick={() => patch({ columnVariables: [...columns, { column: '', name: '' }] })}
              >
                {t.hookColumnVarAdd}
              </Button>
            </div>
            {columns.map((col, ci) => (
              <div className="at-hook-sql-col-row" key={ci}>
                <Input
                  className="at-mono"
                  name={`col-${ci}-column`}
                  data-f={`col-${ci}-column`}
                  value={col.column}
                  placeholder="status"
                  aria-label={t.colHookColumn}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={off}
                  onChange={patchColumn(ci, 'column')}
                />
                <span className="at-hook-sql-arrow" aria-hidden="true">→</span>
                <Input
                  className="at-mono"
                  name={`col-${ci}-name`}
                  data-f={`col-${ci}-name`}
                  value={col.name}
                  placeholder="userStatus"
                  aria-label={t.colVariable}
                  spellCheck={false}
                  autoComplete="off"
                  disabled={off}
                  onChange={patchColumn(ci, 'name')}
                />
                <Button
                  variant="text"
                  color="danger"
                  className="at-kv-del"
                  icon={<AppIcon icon={X} size={14} />}
                  title={t.actionRemove}
                  aria-label={t.actionRemove}
                  disabled={off}
                  onClick={() => patch({ columnVariables: columns.filter((_, i) => i !== ci) })}
                />
              </div>
            ))}
            {!columns.length ? <span className="at-hint at-hook-sql-empty">{t.hookColumnVarsEmpty}</span> : null}
          </div>
        </div>
      );
    }

    if (type === 'script') {
      return (
        <div key={hook.id} className="at-hook-card" data-idx={idx}>
          <div className="at-hook-row at-hook-row--head">
            {toggle}
            {typeSelect}
            <span className="at-hint at-hook-script-hint">{t.hookScriptHint}</span>
            {delBtn}
          </div>
          <Input.TextArea
            className="at-hook-code"
            name="code"
            data-f="code"
            rows={5}
            spellCheck={false}
            autoComplete="off"
            maxLength={HOOK_SCRIPT_MAX_CHARS}
            placeholder={t.hookScriptPlaceholder}
            aria-label={t.colHookCode}
            disabled={off}
            value={hook.code || ''}
            onChange={(e) => patch({ code: e.target.value })}
          />
        </div>
      );
    }

    if (type === 'setVar') {
      // 存量设置变量：只读回显，可停用 / 删除 / 改类型；新配置用环境变量、提取或脚本。
      return (
        <div key={hook.id} className="at-hook-card" data-idx={idx}>
          <div className="at-hook-row">
            {toggle}
            {typeSelect}
            <Input
              className="at-mono"
              name="name"
              data-f="name"
              value={hook.name || ''}
              placeholder="token"
              aria-label={t.colVariable}
              spellCheck={false}
              autoComplete="off"
              disabled
            />
            <Input
              name="value"
              data-f="value"
              value={hook.value || ''}
              aria-label={t.colValue}
              spellCheck={false}
              autoComplete="off"
              disabled
            />
            {delBtn}
          </div>
          <span className="at-hint">{t.hookLegacySetVarHint}</span>
        </div>
      );
    }

    const nameField = <span className="at-hook-dash" aria-hidden="true">—</span>;
    const valueInput = (
      <Input
        className="at-num"
        type="number"
        min={1}
        max={HOOK_WAIT_MAX_MS}
        step={1}
        name="ms"
        data-f="ms"
        value={String(Math.floor(Number(hook.ms)) || '')}
        placeholder={String(HOOK_WAIT_MAX_MS / 10)}
        aria-label={t.colHookMs}
        disabled={off}
        onChange={(e) => {
          const ms = Math.floor(Number(e.target.value));
          if (Number.isFinite(ms) && ms > 0) patch({ ms: Math.min(ms, HOOK_WAIT_MAX_MS) });
        }}
      />
    );
    return (
      <div key={hook.id} className="at-hook-card" data-idx={idx}>
        <div className="at-hook-row">
          {toggle}
          {typeSelect}
          {nameField}
          {valueInput}
          {delBtn}
        </div>
      </div>
    );
  };

  /* ---------- 统一后置操作（断言 / 提取与钩子同列） ---------- */

  const countOps = (kind: PostOp['type']): number =>
    opRows.filter((op) => op.type === kind && op.enabled !== false).length;
  const countHookOps = (): number =>
    opRows.filter((op) => op.type !== 'assert' && op.type !== 'extract' && op.enabled !== false).length;

  const patchOp = (id: string, patch: Partial<PostOp>) => {
    if (!onPostOpsChange) return;
    onPostOpsChange(opRows.map((op) => (op.id === id ? ({ ...op, ...patch } as PostOp) : op)));
  };

  const removeOp = (id: string) => {
    onPostOpsChange?.(opRows.filter((op) => op.id !== id));
  };

  const addPostOp = (kind: PostOp['type']) => {
    if (opRows.length >= MAX_POST_OPS_TOTAL) {
      message.warning(t.postOpsLimit(MAX_POST_OPS_TOTAL));
      return;
    }
    if (kind === 'assert') {
      if (countOps('assert') >= MAX_ASSERTIONS) {
        message.warning(t.assertionLimit(MAX_ASSERTIONS));
        return;
      }
      const row = defaultAssertion();
      onPostOpsChange?.([...opRows, { ...row, type: 'assert' }]);
    } else if (kind === 'extract') {
      if (countOps('extract') >= MAX_EXTRACTS) {
        message.warning(t.extractLimit(MAX_EXTRACTS));
        return;
      }
      const row = defaultExtract();
      onPostOpsChange?.([...opRows, { ...row, type: 'extract', id: row.id }]);
    } else {
      if (countHookOps() >= HOOK_LIMIT) {
        message.warning(t.hookLimit(HOOK_LIMIT));
        return;
      }
      onPostOpsChange?.([...opRows, defaultHook(kind as HookType)]);
    }
    setPendingFocus({ pane: 'post', kind: kind === 'assert' || kind === 'extract' ? 'last-rule' : 'last-hook' });
  };

  const addPostOpMenu: MenuProps = {
    items: [
      { key: 'assert', label: t.assertTab },
      { key: 'extract', label: t.extractTab },
      { type: 'divider' },
      { key: 'script', label: t.hookTypeScript },
      { key: 'sql', label: t.hookTypeSql },
      { key: 'wait', label: t.hookTypeWait },
    ],
    onClick: ({ key }) => addPostOp(key as PostOp['type']),
  };

  const validateRules = (): string => {
    const issue = validatePostOps(opRows);
    if (!issue) return '';
    setActive('post');
    setPendingFocus({
      pane: 'post',
      kind: 'issue',
      index: issue.index,
      field: issue.issue === 'extractVariable' ? 'variable' : 'property',
    });
    if (issue.issue === 'extractVariable') return t.variableNameInvalid;
    return t.propertyRequired;
  };

  /* ---------- docs tab ---------- */

  useEffect(() => {
    if (docsSig === docsDraftSigRef.current) return;
    docsDraftSigRef.current = docsSig;
    setDocsDraft(docs);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [docsSig]);

  const patchDoc = (patch: Partial<ApiDoc>) => {
    if (!docsDraft) return;
    const next: ApiDoc = { ...docsDraft, ...patch };
    setDocsDraft(next);
    docsDraftSigRef.current = JSON.stringify([
      next.summary,
      next.description,
      next.contentType,
      next.bodyExample,
      next.params,
      next.bodyFields,
    ]);
    onDocChange?.(next);
  };

  const docParams = (docsDraft && Array.isArray(docsDraft.params) ? docsDraft.params : []) as ApiDocParam[];
  const docFields = (docsDraft && Array.isArray(docsDraft.bodyFields) ? docsDraft.bodyFields : []) as ApiDocBodyField[];

  const docRowField = (
    rows: DocDraftRow[],
    listName: 'params' | 'bodyFields',
    idx: number,
    field: string,
    next: unknown,
  ) => {
    const list = [...rows];
    if (idx >= list.length) list.push(listName === 'params' ? { name: '', in: 'query', type: '', required: false, example: '', description: '' } : { name: '', type: '', required: false, description: '' });
    const target = { ...(list[idx] as DocDraftRow), [field]: next };
    list[idx] = target;
    patchDoc({ [listName]: list } as Partial<ApiDoc>);
  };

  const removeDocRow = (listName: 'params' | 'bodyFields', idx: number) => {
    const list = (listName === 'params' ? docParams : docFields).filter((_, i) => i !== idx);
    patchDoc({ [listName]: list } as Partial<ApiDoc>);
  };

  /** 字段行的类型下拉一次写两键（type + modelId）：基础类型清引用，模型项固定 type=object。 */
  const docRowFieldType = (idx: number, next: string) => {
    const list = [...docFields];
    if (idx >= list.length) list.push({ name: '', type: '', required: false, description: '' });
    const target: ApiDocBodyField = { ...(list[idx] as ApiDocBodyField) };
    const model = (models ?? []).find((m) => m.id === next);
    if (model) {
      target.type = 'object';
      target.modelId = model.id;
    } else {
      target.type = next;
      if (target.modelId) delete target.modelId;
    }
    list[idx] = target;
    patchDoc({ bodyFields: list });
  };

  /** 按文档（含引用的数据模型）生成请求体示例：写入 body 草稿并切到 json；内容类型留空时补 JSON。 */
  const generateBodyExample = () => {
    const json = buildBodyExampleJson(docFields, modelMap);
    if (json === null) return;
    emit({ bodyType: 'json', body: json, contentType: asText(value.contentType).trim() || 'application/json' });
  };

  const renderDocParamRow = (param: ApiDocParam | null, idx: number) => {
    const blank = param === null;
    const p: ApiDocParam = param || { name: '', in: 'query', type: '', required: false, example: '', description: '' };
    const field = (name: keyof ApiDocParam) => (e: React.ChangeEvent<HTMLInputElement>) =>
      docRowField(docParams as unknown as DocDraftRow[], 'params', idx, name, e.target.value);
    const typeValue = (p.type || '').trim();
    return (
      <div key={idx} className="at-docedit-row" role="row" data-dp={idx}>
        <Input
          className="at-mono"
          data-df="name"
          value={p.name || ''}
          placeholder={t.colName}
          aria-label={t.colName}
          spellCheck={false}
          autoComplete="off"
          disabled={disabled}
          onChange={field('name')}
        />
        <Select
          value={p.in || 'query'}
          options={PARAM_LOCS.map((loc) => ({ value: loc, label: t.paramInLabels[loc] || loc }))}
          aria-label={t.colIn}
          disabled={disabled}
          onChange={(loc) => docRowField(docParams as unknown as DocDraftRow[], 'params', idx, 'in', loc)}
        />
        <Select
          className="at-mono"
          data-df="type"
          value={typeValue}
          options={docTypeOptions(typeValue)}
          allowClear
          placeholder={t.colType}
          aria-label={t.colType}
          disabled={disabled}
          onChange={(next) => docRowField(docParams as unknown as DocDraftRow[], 'params', idx, 'type', next ?? '')}
        />
        <span className="at-docedit-check">
          <Checkbox
            data-df="required"
            checked={Boolean(p.required)}
            aria-label={t.colRequired}
            title={t.colRequired}
            disabled={disabled}
            onChange={(e) => docRowField(docParams as unknown as DocDraftRow[], 'params', idx, 'required', e.target.checked)}
          />
        </span>
        <Input
          data-df="example"
          value={p.example || ''}
          placeholder={t.colExample}
          aria-label={t.colExample}
          spellCheck={false}
          autoComplete="off"
          disabled={disabled}
          onChange={field('example')}
        />
        <Input
          data-df="description"
          value={p.description || ''}
          placeholder={t.colDescription}
          aria-label={t.colDescription}
          spellCheck={false}
          autoComplete="off"
          disabled={disabled}
          onChange={field('description')}
        />
        <Button
          variant="text"
          color="danger"
          className="at-kv-del"
          data-act="del-doc-param"
          icon={<AppIcon icon={X} size={14} />}
          title={t.actionRemove}
          aria-label={t.actionRemove}
          disabled={disabled || blank}
          onClick={() => removeDocRow('params', idx)}
        />
      </div>
    );
  };

  const renderDocFieldRow = (fieldRow: ApiDocBodyField | null, idx: number) => {
    const blank = fieldRow === null;
    const f: ApiDocBodyField = fieldRow || { name: '', type: '', required: false, description: '' };
    const field = (name: keyof ApiDocBodyField) => (e: React.ChangeEvent<HTMLInputElement>) =>
      docRowField(docFields as unknown as DocDraftRow[], 'bodyFields', idx, name, e.target.value);
    const typeValue = (f.type || '').trim();
    const fieldModelId = asText(f.modelId).trim();
    return (
      <div key={idx} className="at-docedit-row" role="row" data-bf={idx}>
        <Input
          className="at-mono"
          data-df="name"
          value={f.name || ''}
          placeholder={t.colField}
          aria-label={t.colField}
          spellCheck={false}
          autoComplete="off"
          disabled={disabled}
          onChange={field('name')}
        />
        <Select
          className="at-mono"
          data-df="type"
          value={fieldModelId || typeValue}
          options={docFieldTypeOptions(typeValue, fieldModelId, models, t.docModelGroup)}
          allowClear
          placeholder={t.colType}
          aria-label={t.colType}
          disabled={disabled}
          onChange={(next) => docRowFieldType(idx, next ?? '')}
        />
        <span className="at-docedit-check">
          <Checkbox
            data-df="required"
            checked={Boolean(f.required)}
            aria-label={t.colRequired}
            title={t.colRequired}
            disabled={disabled}
            onChange={(e) => docRowField(docFields as unknown as DocDraftRow[], 'bodyFields', idx, 'required', e.target.checked)}
          />
        </span>
        <Input
          data-df="description"
          value={f.description || ''}
          placeholder={t.colDescription}
          aria-label={t.colDescription}
          spellCheck={false}
          autoComplete="off"
          disabled={disabled}
          onChange={field('description')}
        />
        <Button
          variant="text"
          color="danger"
          className="at-kv-del"
          data-act="del-doc-field"
          icon={<AppIcon icon={X} size={14} />}
          title={t.actionRemove}
          aria-label={t.actionRemove}
          disabled={disabled || blank}
          onClick={() => removeDocRow('bodyFields', idx)}
        />
      </div>
    );
  };

  const docPane = !docsDraft ? null : (
    <>
      <div className="at-pane-section">
        <div className="at-field">
          <label className="at-label" htmlFor="at-doc-summary">{t.colSummary}</label>
          <Input
            id="at-doc-summary"
            maxLength={500}
            data-doc="summary"
            value={docsDraft.summary || ''}
            autoComplete="off"
            disabled={disabled}
            onChange={(e) => patchDoc({ summary: e.target.value })}
          />
        </div>
        <div className="at-field">
          <label className="at-label" htmlFor="at-doc-description">{t.apiDescription}</label>
          <Input.TextArea
            id="at-doc-description"
            rows={3}
            data-doc="description"
            value={docsDraft.description || ''}
            disabled={disabled}
            onChange={(e) => patchDoc({ description: e.target.value })}
          />
        </div>
      </div>
      <div className="at-pane-section">
        <div className="at-section-title">{t.docApiParams}</div>
        <div className="at-docedit at-docedit--params">
          <div className="at-docedit-head" role="row">
            <span>{t.colName}</span>
            <span>{t.colIn}</span>
            <span>{t.colType}</span>
            <span>{t.colRequired}</span>
            <span>{t.colExample}</span>
            <span>{t.colDescription}</span>
            <span aria-hidden="true" />
          </div>
          {docParams.map((p, idx) => renderDocParamRow(p, idx))}
          {renderDocParamRow(null, docParams.length)}
        </div>
      </div>
      <div className="at-pane-section">
        <div className="at-section-title">{t.docBodySection}</div>
        <div className="at-docedit-body">
          <div className="at-field">
            <label className="at-label" htmlFor="at-doc-ct">Content-Type</label>
            <Input
              id="at-doc-ct"
              maxLength={200}
              data-doc="contentType"
              value={docsDraft.contentType || ''}
              spellCheck={false}
              autoComplete="off"
              placeholder="application/json"
              disabled={disabled}
              onChange={(e) => patchDoc({ contentType: e.target.value })}
            />
          </div>
          <div className="at-field">
            <label className="at-label" htmlFor="at-doc-example">{t.apiBodyExample}</label>
            <Input.TextArea
              id="at-doc-example"
              className="at-mono"
              rows={5}
              spellCheck={false}
              data-doc="bodyExample"
              value={docsDraft.bodyExample || ''}
              disabled={disabled}
              onChange={(e) => patchDoc({ bodyExample: e.target.value })}
            />
          </div>
        </div>
        <div className="at-docedit at-docedit--fields">
          <div className="at-docedit-head" role="row">
            <span>{t.colField}</span>
            <span>{t.colType}</span>
            <span>{t.colRequired}</span>
            <span>{t.colDescription}</span>
            <span aria-hidden="true" />
          </div>
          {docFields.map((f, idx) => renderDocFieldRow(f, idx))}
          {renderDocFieldRow(null, docFields.length)}
        </div>
      </div>
    </>
  );

  /* ---------- body field docs under the body editor ---------- */

  const bodyDocFields = (docsDraft && Array.isArray(docsDraft.bodyFields) ? docsDraft.bodyFields : []).filter(
    (f) => asText(f && f.name).trim(),
  );
  const showBodyDoc = bodyDocFields.length > 0 && value.bodyType !== 'none';

  /* ---------- panes ---------- */

  const countPairs = (rows: KvRow[]) => rows.filter((entry) => entry.key.trim()).length;
  const queryCount = countPairs(value.query);

  const paneParams = (
    <>
      <div className="at-pane-section">
        <div className="at-params-head">
          <span className="at-section-title">{t.pathParamsSection}</span>
          {value.pathParams.length ? <span className="at-count">{value.pathParams.length}</span> : null}
        </div>
        {value.pathParams.length ? (
          <div className="at-kv at-kv--path">
            <div className="at-kv-head" role="row">
              <span>{t.colName}</span>
              <span>{t.colValue}</span>
              <span>{t.colDescription}</span>
              <span aria-hidden="true" />
            </div>
            {value.pathParams.map((row, idx) => {
              const note = docNoteOf(findDocParam(docsDraft, 'path', { name: row.name }));
              return (
                <div key={`${row.name}:${idx}`} className="at-kv-row at-path-row" role="row" data-idx={idx}>
                  <Input
                    className="at-mono"
                    data-f="path-key"
                    value={pathKeyDraft && pathKeyDraft.idx === idx ? pathKeyDraft.value : row.name}
                    placeholder={t.colName}
                    aria-label={t.colName}
                    spellCheck={false}
                    autoComplete="off"
                    disabled={disabled}
                    onChange={(e) => setPathKeyDraft({ idx, value: e.target.value })}
                    onBlur={(e) => renamePathParamCommit(idx, e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        e.currentTarget.blur();
                      }
                    }}
                  />
                  <Input
                    data-f="path-value"
                    value={row.value}
                    placeholder={t.valuePlaceholder}
                    aria-label={t.colValue}
                    spellCheck={false}
                    autoComplete="off"
                    disabled={disabled}
                    onChange={(e) =>
                      emit({
                        pathParams: value.pathParams.map((r, i) => (i === idx ? { ...r, value: e.target.value } : r)),
                      })
                    }
                  />
                  <KvNote note={note} requiredLabel={t.colRequired} />
                  <Button
                    variant="text"
                    color="danger"
                    className="at-kv-del"
                    data-act="del-path"
                    icon={<AppIcon icon={X} size={14} />}
                    title={t.actionRemove}
                    aria-label={t.actionRemove}
                    disabled={disabled}
                    onClick={() => removePathParam(idx)}
                  />
                </div>
              );
            })}
          </div>
        ) : (
          <div className="at-hint">{t.pathParamsEmpty}</div>
        )}
        {value.pathParams.length ? <div className="at-hint">{t.pathParamsHint}</div> : null}
      </div>
      <div className="at-pane-section">
        <div className="at-params-head">
          <span className="at-section-title">{t.queryParamsSection}</span>
          {queryCount ? <span className="at-count">{queryCount}</span> : null}
        </div>
        <KvTable
          value={value.query}
          onChange={(rows) => emit({ query: rows })}
          enabledToggle
          head={[t.colKey, t.colValue]}
          keyPlaceholder={t.queryKeyPlaceholder}
          valuePlaceholder={t.valuePlaceholder}
          docFor={kvDocResolver('query', docsDraft)}
          descLabel={t.colDescription}
          disabled={disabled}
        />
      </div>
    </>
  );

  const paneBody = (
    <>
      <div className="at-body-bar">
        <Segmented<BodyType>
          aria-label={t.colBody}
          value={value.bodyType}
          disabled={disabled}
          options={BODY_TYPES.map((type) => ({ value: type, label: t.bodyTypeLabels[type] }))}
          onChange={(type) => setBodyType(type)}
        />
        <Input
          className="at-ct-input at-mono"
          name="contentType"
          data-f="contentType"
          hidden={value.bodyType === 'none' || value.bodyType === 'multipart'}
          value={value.bodyType === 'none' || value.bodyType === 'multipart' ? '' : value.contentType}
          spellCheck={false}
          autoComplete="off"
          aria-label="Content-Type"
          placeholder={DEFAULT_CONTENT_TYPES[value.bodyType] || ''}
          disabled={disabled}
          onChange={(e) => emit({ contentType: e.target.value })}
        />
        {value.bodyType === 'json' ? (
          <Button
            variant="text"
            color="default"
            data-act="beautify"
            disabled={disabled}
            onClick={beautify}
          >
            {t.actionBeautify}
          </Button>
        ) : null}
        {docFields.length ? (
          <Button
            variant="text"
            color="default"
            data-act="gen-example"
            disabled={disabled}
            title={t.genExampleHint}
            onClick={generateBodyExample}
          >
            {t.genExample}
          </Button>
        ) : null}
      </div>
      <div className="at-body-content">
        {value.bodyType === 'none' ? (
          <div className="at-hint" data-label="bodyNoneHint">
            {t.bodyNoneHint}
          </div>
        ) : value.bodyType === 'multipart' ? (
          <MultipartTable value={mpRows} onChange={onMpRowsChange} disabled={disabled} />
        ) : value.bodyType === 'form' ? (
          <KvTable
            value={formRows}
            onChange={onFormRowsChange}
            keyPlaceholder={t.queryKeyPlaceholder}
            valuePlaceholder={t.valuePlaceholder}
            className="at-kv--inset"
            disabled={disabled}
          />
        ) : (
          <Input.TextArea
            ref={bodyRef}
            className={`at-code-input${value.bodyType === 'json' ? ' at-mono' : ''}${bodyInvalid ? ' is-invalid' : ''}`}
            name="body"
            data-f="body"
            spellCheck={false}
            autoComplete="off"
            aria-label={t.colBody}
            placeholder={t.bodyPlaceholder}
            disabled={disabled}
            value={value.body}
            onChange={(e) => emit({ body: e.target.value })}
          />
        )}
      </div>
      {showBodyDoc ? (
        <div className="at-body-doc" data-f="bodyDoc">
          <div className="at-body-doc-title">{t.fieldDocs(bodyDocFields.length)}</div>
          <div className="at-doc-head" role="row">
            <span>{t.colField}</span>
            <span>{t.colType}</span>
            <span />
            <span>{t.colDescription}</span>
          </div>
          {bodyDocFields.map((field, i) => {
            const name = asText(field && field.name).trim();
            const type = asText(field && field.type).trim();
            const description = asText(field && field.description).trim();
            return (
              <div key={`${name}:${i}`} className="at-doc-field" role="row">
                <span className="at-doc-name at-doc-cell at-mono" title={name}>
                  {name}
                </span>
                <span className="at-doc-type at-doc-cell at-mono" title={type}>
                  {type || '—'}
                </span>
                <span className="at-doc-req at-doc-cell">{field.required ? t.colRequired : ''}</span>
                <span className="at-doc-desc at-doc-cell" title={description}>
                  {description}
                </span>
              </div>
            );
          })}
        </div>
      ) : null}
    </>
  );

  const paneAuth = (
    <>
      <div className="at-pane-section">
        <div className="at-field">
          <div className="at-label">{t.authTypeLabel}</div>
          <Segmented<AuthType>
            className="at-auth-types"
            aria-label={t.authTypeLabel}
            value={value.auth.type}
            disabled={disabled}
            options={AUTH_SEGMENTS.map(([type, labelKey]) => ({ value: type, label: t[labelKey] }))}
            onChange={(type) => emit({ auth: { ...value.auth, type } })}
          />
        </div>
        {value.auth.type === 'bearer' ? (
          <div className="at-field">
            <label className="at-label" htmlFor="at-auth-token">{t.authTokenLabel}</label>
            <Input
              id="at-auth-token"
              className="at-mono"
              data-auth-f="token"
              value={value.auth.token || ''}
              placeholder={t.authTokenPlaceholder}
              spellCheck={false}
              autoComplete="off"
              aria-label={t.authTokenLabel}
              disabled={disabled}
              onChange={(e) => emit({ auth: { ...value.auth, token: e.target.value } })}
            />
          </div>
        ) : null}
        {value.auth.type === 'basic' ? (
          <div className="at-grid at-grid--2">
            <div className="at-field">
              <label className="at-label" htmlFor="at-auth-user">{t.authUsernameLabel}</label>
              <Input
                id="at-auth-user"
                className="at-mono"
                data-auth-f="username"
                value={value.auth.username || ''}
                spellCheck={false}
                autoComplete="off"
                aria-label={t.authUsernameLabel}
                disabled={disabled}
                onChange={(e) => emit({ auth: { ...value.auth, username: e.target.value } })}
              />
            </div>
            <div className="at-field">
              <label className="at-label" htmlFor="at-auth-pass">{t.authPasswordLabel}</label>
              <Input.Password
                id="at-auth-pass"
                className="at-mono"
                data-auth-f="password"
                value={value.auth.password || ''}
                spellCheck={false}
                autoComplete="off"
                aria-label={t.authPasswordLabel}
                disabled={disabled}
                onChange={(e) => emit({ auth: { ...value.auth, password: e.target.value } })}
              />
            </div>
          </div>
        ) : null}
        {value.auth.type === 'apikey' ? (
          <>
            <div className="at-grid at-grid--2">
              <div className="at-field">
                <label className="at-label" htmlFor="at-auth-key">{t.authKeyLabel}</label>
                <Input
                  id="at-auth-key"
                  className="at-mono"
                  data-auth-f="key"
                  value={value.auth.key || ''}
                  placeholder="X-API-Key"
                  spellCheck={false}
                  autoComplete="off"
                  aria-label={t.authKeyLabel}
                  disabled={disabled}
                  onChange={(e) => emit({ auth: { ...value.auth, key: e.target.value } })}
                />
              </div>
              <div className="at-field">
                <label className="at-label" htmlFor="at-auth-value">{t.authValueLabel}</label>
                <Input
                  id="at-auth-value"
                  className="at-mono"
                  data-auth-f="value"
                  value={value.auth.value || ''}
                  placeholder={t.authValuePlaceholder}
                  spellCheck={false}
                  autoComplete="off"
                  aria-label={t.authValueLabel}
                  disabled={disabled}
                  onChange={(e) => emit({ auth: { ...value.auth, value: e.target.value } })}
                />
              </div>
            </div>
            <div className="at-field">
              <div className="at-label">{t.authInLabel}</div>
              <Segmented<'header' | 'query'>
                className="at-auth-types"
                aria-label={t.authInLabel}
                value={value.auth.in === 'query' ? 'query' : 'header'}
                disabled={disabled}
                options={[
                  { value: 'header', label: t.authInHeader },
                  { value: 'query', label: t.authInQuery },
                ]}
                onChange={(next) => emit({ auth: { ...value.auth, in: next } })}
              />
            </div>
          </>
        ) : null}
      </div>
      <p className="at-hint">{t.authHint}</p>
    </>
  );

  const hookPane = (kind: 'pre') => {
    const rows = hooksOf(kind);
    return (
      <>
        <div className="at-hook-list" data-hook={kind} ref={preHostRef}>
          {rows.length ? rows.map((hook, idx) => renderHookRow(kind)(hook, idx)) : (
            <div className="at-hint" data-label={`${kind}Empty`}>
              {t.preHooksEmpty}
            </div>
          )}
        </div>
        <div className="at-pane-foot">
          <Button
            variant="text"
            color="default"
            data-act="add-hook"
            data-hook-add={kind}
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={disabled}
            onClick={() => addHook(kind)}
          >
            {t.actionAddHook}
          </Button>
          <span className="at-hint" data-label={`${kind}Hint`}>
            {t.preHooksHint}
          </span>
        </div>
      </>
    );
  };

  const renderOpRow = (op: PostOp, idx: number) => {
    const off = disabled || op.enabled === false;
    if (isAssertOp(op)) {
      return (
        <div key={op.id} className={`at-rule-row at-op-row at-op-row--assert${off ? ' is-off' : ''}`} role="row" data-idx={idx}>
          <span className="at-op-type" data-op-type="assert" aria-hidden="true">
            {t.assertTab}
          </span>
          <AssertionRowEditor row={op} onChange={(patch) => patchOp(op.id, patch)} disabled={disabled} toggleLabel={t.toggleEnabledTitle} />
          <Button
            variant="text"
            color="danger"
            className="at-kv-del"
            data-act="del-op"
            icon={<AppIcon icon={X} size={14} />}
            title={t.actionRemove}
            aria-label={t.actionRemove}
            disabled={disabled}
            onClick={() => removeOp(op.id)}
          />
        </div>
      );
    }
    if (isExtractOp(op)) {
      return (
        <div key={op.id} className={`at-rule-row at-op-row at-op-row--extract${off ? ' is-off' : ''}`} role="row" data-idx={idx}>
          <span className="at-op-type" data-op-type="extract" aria-hidden="true">
            {t.extractTab}
          </span>
          <ExtractRowEditor row={op} onChange={(patch) => patchOp(op.id, patch)} disabled={disabled} toggleLabel={t.toggleEnabledTitle} />
          <Button
            variant="text"
            color="danger"
            className="at-kv-del"
            data-act="del-op"
            icon={<AppIcon icon={X} size={14} />}
            title={t.actionRemove}
            aria-label={t.actionRemove}
            disabled={disabled}
            onClick={() => removeOp(op.id)}
          />
        </div>
      );
    }
    const hook = op as HookEntry;
    return (
      <div key={op.id} className={`at-op-row${hook.enabled === false ? ' is-off' : ''}`} data-idx={idx}>
        {renderHookRow('pre')(
          hook,
          idx,
          {
            onPatch: (id, patch) => patchOp(id, patch as Partial<PostOp>),
            onType: (rowIdx, nextType) => {
              const rows = opRows as HookEntry[];
              const current = rows[rowIdx];
              if (!current || current.type === nextType) return;
              onPostOpsChange?.(
                opRows.map((row, i) =>
                  i === rowIdx ? { ...defaultHook(nextType), enabled: current.enabled, id: row.id } : row,
                ),
              );
            },
            onRemove: (id) => removeOp(id),
          },
        )}
      </div>
    );
  };

  const postOpsPane = (
    <>
      <div className="at-hook-list" data-hook="post" data-rule-host="post" ref={postHostRef}>
        {opRows.length ? (
          opRows.map((op, idx) => renderOpRow(op, idx))
        ) : (
          <div className="at-hint" data-label="postOpsEmpty">
            {t.postOpsEmpty}
          </div>
        )}
      </div>
      <div className="at-pane-foot">
        <Dropdown trigger={['click']} menu={addPostOpMenu}>
          <Button
            variant="text"
            color="default"
            data-act="add-op"
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={disabled}
          >
            {t.postOpsAddLabel}
          </Button>
        </Dropdown>
        <span className="at-hint" data-label="postHint">
          {t.postOpsHint}
        </span>
      </div>
    </>
  );

  /* ---------- method + URL bar ---------- */

  const methodKindCls = methodKind(value.method);
  const methodOptions = (METHODS as readonly string[]).includes(value.method)
    ? (METHODS as readonly string[]).map((m) => ({ value: m, label: m }))
    : [...(METHODS as readonly string[]).map((m) => ({ value: m, label: m })), { value: value.method, label: value.method }];
  const prefixRaw = asText(urlPrefix).trim();
  const fullUrl = /^https?:\/\//i.test(value.path.trim());
  const prefixBase = prefixRaw.replace(/\/+$/, '');
  // 前缀不自带尾斜杠：路径以 / 开头时界面直接读作单斜杠，避免出现 /api//experts/… 的错觉。
  const prefixText = !prefixBase || fullUrl ? '' : value.path.trimStart().startsWith('/') ? prefixBase : `${prefixBase}/`;

  const urlField = (
    <div className="at-urlbar">
      <Select
        className={`at-method-select at-method--${methodKindCls}`}
        variant="borderless"
        value={value.method}
        options={methodOptions}
        popupMatchSelectWidth={false}
        aria-label={t.methodLabel}
        disabled={disabled}
        onChange={(next) => emit({ method: next as HttpMethod })}
      />
      {prefixText ? (
        <span
          className="at-url-prefix"
          data-f="prefix"
          title={prefixText}
          aria-label={prefixText}
          onClick={() => pathRef.current?.focus()}
        >
          {prefixText}
        </span>
      ) : null}
      <Input
        ref={pathRef}
        className={`at-url-input at-mono${pathInvalid ? ' is-invalid' : ''}`}
        variant="borderless"
        name="path"
        data-f="path"
        value={value.path}
        placeholder={pathPlaceholder ?? t.pathPlaceholder}
        aria-label={t.pathLabel}
        spellCheck={false}
        autoComplete="off"
        disabled={disabled}
        onChange={(e) => {
          const nextPath = e.target.value;
          setPathInvalid(false);
          pathSeenRef.current = nextPath;
          emit({
            path: nextPath,
            pathParams: syncPathParams(nextPath, value.pathParams, docsDraft, { fillExample: true }),
          });
        }}
      />
      {urlActions}
    </div>
  );

  /* ---------- sections ---------- */

  const counts: Partial<Record<EditorSubtab, number>> = {
    headers: countPairs(value.headers),
    params: queryCount + value.pathParams.length,
    auth: value.auth.type !== 'none' ? 1 : 0,
    pre: value.pre.filter((hook) => hook.enabled !== false).length,
    post: opRows.filter((op) => op.enabled !== false).length,
  };

  const panes: Record<EditorSubtab, React.ReactNode> = {
    headers: (
      <KvTable
        value={value.headers}
        onChange={(rows) => emit({ headers: rows })}
        enabledToggle
        head={[t.colKey, t.colValue]}
        keyPlaceholder={t.headerKeyPlaceholder}
        valuePlaceholder={t.valuePlaceholder}
        docFor={kvDocResolver('header', docsDraft)}
        descLabel={t.colDescription}
        disabled={disabled}
      />
    ),
    params: paneParams,
    body: paneBody,
    auth: paneAuth,
    pre: hookPane('pre'),
    post: postOpsPane,
    docs: docPane,
  };

  const sectionOptions = SUB_LABEL_KEYS.filter(([name]) => (name === 'docs' ? docsAvailable : true)).map(
    ([name, labelKey]) => ({
      value: name,
      label: (
        <span className="at-editor-tab">
          <span>{t[labelKey] as string}</span>
          {counts[name] ? <span className="at-count">{counts[name]}</span> : null}
        </span>
      ),
    }),
  );

  /* ---------- imperative handle ---------- */

  useImperativeHandle(
    ref,
    (): RequestEditorHandle => ({
      validateRules,
      isBodyValid: () => value.bodyType !== 'json' || value.body.trim() === '' || parseJson(value.body) !== undefined,
      switchSubtab: (name) => setActive(name),
      focusPath: () => pathRef.current?.focus(),
      flagPathInvalid: () => setPathInvalid(true),
      focusBody: () => {
        setActive('body');
        setPendingFocus({ pane: 'body', kind: 'textarea' });
      },
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [value, opRows, host.lang],
  );

  return (
    <div className="at-editor" ref={rootRef}>
      {urlField}
      <div className="at-editor-subtabs">
        <Segmented<EditorSubtab>
          aria-label={t.request}
          value={activeTab}
          options={sectionOptions}
          onChange={(next) => setActive(next)}
        />
      </div>
      <div className="at-editor-panes">
        <div className={`at-editor-pane${activeTab === 'body' ? '' : ' at-keep-scroll'}`} data-pane={activeTab}>
          {panes[activeTab]}
        </div>
      </div>
    </div>
  );
});
