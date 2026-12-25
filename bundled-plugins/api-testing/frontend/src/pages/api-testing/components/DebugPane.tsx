/**
 * The debug console (right half of the「接口」tab), ported line-by-line from the vanilla
 * `ui/debug.js`: the parent hands it an api id (draft mode — edits save back to the api's
 * debug draft automatically), a case id (inline case editing) or a new-case seed. One context
 * row on top, one row of save / send buttons, the path-param docs line, and the
 * 定义 / 文档 + request editor / response viewer split below. 文档模式渲染人读的接口文档
 * （ApiDocView，分区展示、有则显示）；统一后置操作列表（断言 / 提取与钩子同列）跟随请求
 * 一起保存与发送。
 *
 * Parent contract (ApiTab):
 * - switch rows through `apiId` / `caseId` / `newCaseSeed`; call the handle's `confirmLeave()`
 *   before switching (the pane prompts only when a case has unsaved edits);
 * - `newCaseSeed` transitions re-confirm through `confirmLeave` like the vanilla `newCase`;
 *   give each entry a different content (or `nonce`) — identical seeds do not retrigger;
 * - all async flows run on refs (vanilla `S`), guarded by select / case / send seq numbers.
 *
 * Deliberate deviations from the vanilla pane, forced by the delivered React editor:
 * - the method + URL row renders inside RequestEditor (`urlPrefix` / `pathPlaceholder` props),
 *   so `.at-urlbar` carries only the save / send buttons (right-aligned like the vanilla row);
 * - the context bar shows code / name only after `apis/get` resolves (props carry ids only);
 * - send success reports through `onApiTested` (vanilla `applyApiStatus`) plus `onWrite`;
 * - the handle additionally exposes `updateApi` (vanilla `AT.debug.updateApi`) for the edit drawer.
 */
import React, { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react';
import { App as AntdApp, Button, Input, Segmented, Select, Tooltip } from 'antd';
import type { InputRef } from 'antd';
import { FileText, Pencil, Plus, Send, Trash2, Upload, X } from 'lucide-react';
import { useConfirmAction } from '../../../components/ConfirmDialog';
import { EmptyData } from '../../../components/empty';
import { AppIcon } from '../../../components/icon/AppIcon';
import { useHost } from '../../../hooks/useHost';
import { useEnvs } from '../../../hooks/useEnvs';
import { getCopy } from '../../../i18n';
import {
  canWriteLibrary,
  codedError,
  prepare,
  projectWrite,
  read,
  readVersion,
  resolveError,
  write,
} from '../../../api';
import { parseJson } from '../../../utils/format';
import type { LinkedTestCase, PostOp, RequestPayload } from '../../../types';
import { ApiDocView } from './ApiDocView';
import { RequestEditor } from './request-editor/RequestEditor';
import type { RequestEditorHandle } from './request-editor/RequestEditor';
import { ResponseViewer } from './request-editor/ResponseViewer';
import type { ResponseViewerProps } from './request-editor/ResponseViewer';
import { collectModelIds } from './apiModelRefs';
import type { ApiModelBrief, ApiModelRow } from './apiModelRefs';
import {
  assertionsOfOps,
  collectRequest,
  defaultAssertionOp,
  emptyRequest,
  extractsOfOps,
  normalizePayload,
  normalizePostOps,
  syncPathParams,
} from './request-editor/rules';
import { bodyBlockNodes } from './request-editor/json';
import { isMultipartContentType, multipartBodyFromDefinition } from './request-editor/multipart';
import type { ApiDoc, SendResult, SendResultRequestInfo } from './request-editor/types';

const SAVE_DEBOUNCE_MS = 600;

function str(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

function methodKindOf(method: string): string {
  const m = str(method).toLowerCase();
  return /^[a-z]+$/.test(m) ? m : 'other';
}

/** Tolerant view of an `apis/get` item (the worker owns the real shape). */
interface ApiDetail {
  id?: unknown;
  code?: unknown;
  name?: unknown;
  method?: unknown;
  path?: unknown;
  summary?: unknown;
  description?: unknown;
  contentType?: unknown;
  bodyExample?: unknown;
  params?: unknown;
  bodyFields?: unknown;
  versionId?: unknown;
}

/** Tolerant view of a `tests/get` item. */
interface CaseDetail {
  id?: unknown;
  apiId?: unknown;
  name?: unknown;
  request?: unknown;
  assertions?: unknown;
  extracts?: unknown;
  testCase?: unknown;
}

interface DraftState {
  item?: unknown;
  assertions?: unknown;
  extracts?: unknown;
}

export interface DebugPaneNewCaseSeed {
  apiId: string;
  name?: string;
  request?: RequestPayload;
  /** 「保存为接口用例」带进来的预填算未保存改动：切换前要经 confirmLeave 确认（原生 prefill.dirty）。 */
  dirty?: boolean;
  /** 载入后聚焦名称输入框，默认 true（原生 prefill.focusName）。 */
  focusName?: boolean;
  /** 同内容 seed 不会重新触发；父层重复进入新建用例时换一个值。 */
  nonce?: unknown;
}

/** 接口编辑抽屉保存后经 handle.updateApi 同步进调试台（原生 AT.debug.updateApi 的入参）。 */
export interface DebugApiUpdate {
  id: string;
  code?: unknown;
  name?: unknown;
  method?: unknown;
  path?: unknown;
  params?: unknown;
  bodyFields?: unknown;
  bodyExample?: unknown;
  contentType?: unknown;
  summary?: unknown;
  description?: unknown;
}

export interface DebugPaneProps {
  /** 调试中的接口（树点接口行）：草稿按接口自动保存。 */
  apiId?: string;
  /** 调试中的接口用例（树点用例行）：内联编辑。 */
  caseId?: string;
  /** 新建用例模式：方法 / 路径 / 参数 / 请求体示例从接口定义带入（无 request 时取一次 apis/get）。 */
  newCaseSeed?: DebugPaneNewCaseSeed | null;
  /** 保存 / 新建用例成功回调（树刷新）。 */
  onSavedCase: (caseId: string, isNew: boolean) => void;
  /** 头部「删除」入口：删除当前打开的接口用例（父层复用树删除的确认、刷新与取消选中链路）；仅已保存用例出现。 */
  onDeleteCase?: () => void;
  /** 上下文栏「编辑接口」按钮。 */
  onEditApi: (apiId: string) => void;
  /** debug/send 成功（带接口上下文）等写动作后回调（父层 afterWrite('apis')）。 */
  onWrite: () => void;
  /**
   * 「放弃修改？」弹窗的备选出口。默认组合（ApiTab 把 confirmLeave 委托回 handle）下
   * 本组件自己弹确认框、不经它——从本组件内部调用它会回到 handle 造成递归。
   */
  confirmLeave: () => Promise<boolean>;
  /** 上下文栏「退出」后清掉树选中（原生 AT.apis.clearSelection）；不传时只在本组件内退出。 */
  onDetach?: () => void;
  /** 发送成功且带接口上下文时的本地置位钩子（原生 AT.apis.applyApiStatus(id, 'tested')）。 */
  onApiTested?: (apiId: string) => void;
  /** 空态入口：新建接口（父层打开接口对话框）。 */
  onCreateApi?: () => void;
  /** 空态入口：新建接口用例（父层弹接口选择框）。 */
  onCreateCase?: () => void;
  /** 空态入口：导入接口。 */
  onImport?: () => void;
}

export interface DebugPaneHandle {
  /** 用例有未保存改动时弹「放弃修改？」；没有在编用例或无改动时直接放行（vanilla AT.debug.confirmLeave）。 */
  confirmLeave: () => Promise<boolean>;
  /** 接口编辑抽屉保存后同步上下文栏与接口文档（原生 AT.debug.updateApi）。 */
  updateApi: (item: DebugApiUpdate) => void;
}

interface ApiContext {
  id: string;
  code: string;
  name: string;
  method: string;
  path: string;
}

interface CaseContext {
  id: string;
  apiId: string;
  name: string;
  testCase: LinkedTestCase | null;
}

/** 归属接口下拉的候选行（apis/list 全量精简形）。 */
interface PickApiOption {
  id: string;
  name?: unknown;
  method?: unknown;
  path?: unknown;
  module?: unknown;
}

type Target =
  | { kind: 'none' }
  | { kind: 'api'; apiId: string }
  | { kind: 'case'; caseId: string }
  | { kind: 'new-case'; seed: DebugPaneNewCaseSeed };

function targetKeyOf(target: Target): string {
  switch (target.kind) {
    case 'none':
      return 'none';
    case 'api':
      return `api:${target.apiId}`;
    case 'case':
      return `case:${target.caseId}`;
    case 'new-case':
      return `seed:${JSON.stringify(target.seed)}`;
  }
}

/** 接口文档签名：任一文档字段变了才回存（vanilla docSigOf）。 */
function docSigOf(doc: ApiDoc): string {
  return JSON.stringify([doc.params, doc.bodyFields, doc.bodyExample, doc.contentType, doc.summary, doc.description]);
}

/** 接口定义 → 编辑器的文档上下文（vanilla docFromApi）。 */
function docFromApi(api: ApiDetail | null): ApiDoc {
  const cloneList = (raw: unknown): unknown[] =>
    (Array.isArray(raw) ? raw : []).map((item) => ({ ...((item && typeof item === 'object' ? item : {}) as object) }));
  return {
    params: cloneList(api?.params) as ApiDoc['params'],
    bodyFields: cloneList(api?.bodyFields) as ApiDoc['bodyFields'],
    bodyExample: str(api?.bodyExample),
    contentType: str(api?.contentType),
    summary: str(api?.summary),
    description: str(api?.description),
  };
}

/** 接口定义里的参数 / 请求体示例 → 调试台请求（第一次打开某个接口、还没有草稿时用）。 */
function requestFromApi(api: ApiDetail | null): Record<string, unknown> {
  const params = Array.isArray(api?.params) ? (api?.params as unknown[]) : [];
  const pick = (where: string) =>
    params
      .filter((p): p is Record<string, unknown> => Boolean(p) && typeof p === 'object')
      .filter((p) => str(p.in) === where && str(p.name).trim())
      .map((p) => ({ key: str(p.name).trim(), value: str(p.example), enabled: true }));
  const body = str(api?.bodyExample);
  const contentTypeRaw = str(api?.contentType);
  const contentType = contentTypeRaw.toLowerCase();
  let bodyType = 'none';
  let bodyValue = body;
  if (isMultipartContentType(contentTypeRaw)) {
    bodyType = 'multipart';
    bodyValue = multipartBodyFromDefinition(body);
  } else if (body) {
    // 显式的内容类型优先：表单接口的示例体恰好是 JSON 字符串时也不能当成 JSON 发。
    if (contentType.includes('json')) bodyType = 'json';
    else if (contentType.includes('x-www-form-urlencoded')) bodyType = 'form';
    else if (parseJson(body) !== undefined) bodyType = 'json';
    else bodyType = 'raw';
  }
  return {
    method: str(api?.method).toUpperCase() || 'GET',
    path: str(api?.path),
    contentType: str(api?.contentType),
    query: pick('query'),
    headers: pick('header'),
    pathParams: pick('path'),
    auth: { type: 'none' },
    bodyType,
    body: bodyType === 'none' ? '' : bodyValue,
    pre: [],
    post: [],
  };
}

/** 渲染态与逻辑双轨：异步流程全部读 ref（对齐原生 S 对象），state 只管渲染。 */
function useRefState<T>(initial: T) {
  const ref = useRef<T>(initial);
  const [value, setValue] = useState<T>(initial);
  const set = useCallback((next: T) => {
    ref.current = next;
    setValue(next);
  }, []);
  return { ref, value, set };
}

type ViewerState = ResponseViewerProps['state'];

export const DebugPane = forwardRef<DebugPaneHandle, DebugPaneProps>(function DebugPane(props, ref) {
  const host = useHost();
  const t = getCopy(host.lang);
  const envs = useEnvs();
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();

  /* ---------- 渲染态（ref 同步） ---------- */

  const request = useRefState<RequestPayload>(emptyRequest());
  const postOps = useRefState<PostOp[]>([]);
  const docs = useRefState<ApiDoc | null>(null);
  /** 版本内的数据模型（引用下拉的「数据模型」分组）：id + name，随接口载入按其版本取一次。 */
  const apiModels = useRefState<ApiModelBrief[]>([]);
  /** 引用模型的字段表（文档展开 / 示例生成）：文档字段行出现的 modelId 经 models/expand 取齐。 */
  const modelMap = useRefState<Record<string, ApiModelRow>>({});
  const apiCtx = useRefState<ApiContext | null>(null);
  const caseCtx = useRefState<CaseContext | null>(null);
  const caseName = useRefState('');
  const caseDirty = useRefState(false);
  const caseSaving = useRefState(false);
  const sending = useRefState(false);
  const viewer = useRefState<ViewerState>({ kind: 'empty' });
  /** 顶层视图模式：定义（编辑器）/ 文档（人读的接口文档）。 */
  const [paneMode, setPaneMode] = useState<'edit' | 'doc'>('edit');
  /** 未选中任何接口 / 用例时的「临时请求」模式：照常编辑与发送，但不自动保存。 */
  const [adHoc, setAdHoc] = useState(false);
  // 「文档」模式只对接口上下文有意义（WHTEST-2000）：切到用例 / 新建用例时回退编辑器，
  // 否则左列只剩一份空白文档视图。
  const [nameInvalid, setNameInvalid] = useState(false);

  /* ---------- 竞态与保存链（vanilla S 的 ref 部分） ---------- */

  const selectSeqRef = useRef(0);
  const caseSeqRef = useRef(0);
  const sendSeqRef = useRef(0);
  /** 引用展开的取数代数：换接口即作废在途的 models/expand，落定后不写进新接口的映射。 */
  const modelSeqRef = useRef(0);
  /** 当前接口文档所属的版本：引用展开按它取（接口可能来自其它版本的视图）。 */
  const docsVersionRef = useRef('');
  const draftReadyRef = useRef(false);
  const draftSigRef = useRef('');
  const docSigRef = useRef('');
  const warnShownRef = useRef(false);
  const docWarnShownRef = useRef(false);
  const saveChainRef = useRef<Promise<void>>(Promise.resolve());
  const docChainRef = useRef<Promise<void>>(Promise.resolve());
  const draftTimerRef = useRef<number | null>(null);
  const docTimerRef = useRef<number | null>(null);
  const editorRef = useRef<RequestEditorHandle | null>(null);
  const editorHostRef = useRef<HTMLDivElement | null>(null);
  const nameInputRef = useRef<InputRef | null>(null);
  /** 新建用例没有接口上下文时的归属接口候选（调试台直开「保存为接口用例」，WHTEST-1959）。 */
  const [pickApiRows, setPickApiRows] = useState<PickApiOption[]>([]);
  const [pickApiCapped, setPickApiCapped] = useState(0);
  const envRef = useRef(envs.selectedEnv);
  envRef.current = envs.selectedEnv;
  const nodeIdRef = useRef(envs.selectedNodeId);
  nodeIdRef.current = envs.selectedNodeId;
  /** 异步流程（保存 / 发送 / 退出）里读回调用：memo 化的闭包不钉住某一次渲染的 props。 */
  const propsRef = useRef(props);
  propsRef.current = props;

  /* ---------- 目标（调试中的接口 / 用例 / 新建用例） ---------- */

  const targetRef = useRef<Target>({ kind: 'none' });
  const [targetKey, setTargetKey] = useState('none');
  const loadedKeyRef = useRef<string | null>(null);

  /**
   * 离开用例编辑前确认未保存改动（vanilla AT.debug.confirmLeave）：对话框在本组件里弹，
   * handle.confirmLeave 把它暴露给父层切行 / 清空前调用——父层的 confirmLeave 又委托回
   * handle，所以本组件内部一律走这里，不能调 props.confirmLeave（会递归）。
   */
  const confirmLeave = useCallback((): Promise<boolean> => {
    const cs = caseCtx.ref.current;
    if (!cs || !caseDirty.ref.current) return Promise.resolve(true);
    return confirmAsk({
      title: t.discardChangesTitle,
      message: t.discardChangesMsg,
      confirmLabel: t.discardAction,
      cancelLabel: t.cancel,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caseCtx.ref, caseDirty.ref, confirmAsk, t]);

  const applyTarget = useCallback((next: Target) => {
    targetRef.current = next;
    if (next.kind !== 'none') setAdHoc(false);
    setTargetKey(targetKeyOf(next));
  }, []);

  /** 只换目标、不触发装载（保存用例成功后父层把选中切到这条用例：内容就是刚写的，不再重取）。 */
  const adoptTarget = useCallback((next: Target) => {
    targetRef.current = next;
    loadedKeyRef.current = targetKeyOf(next);
    setTargetKey(loadedKeyRef.current);
  }, []);

  /* ---------- 调试草稿（600ms 去抖 + 串行链，签名没变不写） ---------- */

  const scheduleDraftSave = useCallback(() => {
    if (!apiCtx.ref.current) return;
    if (draftTimerRef.current !== null) window.clearTimeout(draftTimerRef.current);
    draftTimerRef.current = window.setTimeout(() => {
      draftTimerRef.current = null;
      void flushDraftSave();
    }, SAVE_DEBOUNCE_MS);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const flushDraftSave = useCallback((): Promise<void> => {
    if (draftTimerRef.current !== null) {
      window.clearTimeout(draftTimerRef.current);
      draftTimerRef.current = null;
    }
    const api = apiCtx.ref.current;
    if (!api || !draftReadyRef.current) return saveChainRef.current;
    const requestPayload = collectRequest(request.ref.current);
    // 统一后置操作随 request.post 落库；顶层两数组送派生副本（兼容读源，后端以 post 为准）。
    const assertionRows = assertionsOfOps(requestPayload.post);
    const extractRows = extractsOfOps(requestPayload.post);
    const sig = JSON.stringify([requestPayload]);
    if (sig === draftSigRef.current) return saveChainRef.current;
    const apiId = api.id;
    // 保存链串行：后一次排在前一次之后，避免两次保存乱序把新参数覆盖成旧的。
    const chain = saveChainRef.current
      .then(async () => {
        await projectWrite('debug/save-draft', { apiId, request: requestPayload, assertions: assertionRows, extracts: extractRows });
        if (apiCtx.ref.current?.id === apiId) draftSigRef.current = sig;
      })
      .catch((err: unknown) => {
        // 只读项目 / 网络错误：不打断调试，只提示一次；下次改动会再试，失败绝不自动重试。
        if (!warnShownRef.current) {
          warnShownRef.current = true;
          message.error(resolveError(err));
        }
      });
    saveChainRef.current = chain;
    return chain;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [message]);

  /* ---------- 接口文档回存（600ms 去抖 + 串行链，只带文档字段） ---------- */

  const scheduleDocSave = useCallback(() => {
    if (!apiCtx.ref.current || !docs.ref.current) return;
    if (docTimerRef.current !== null) window.clearTimeout(docTimerRef.current);
    docTimerRef.current = window.setTimeout(() => {
      docTimerRef.current = null;
      void flushDocSave();
    }, SAVE_DEBOUNCE_MS);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const flushDocSave = useCallback((): Promise<void> => {
    if (docTimerRef.current !== null) {
      window.clearTimeout(docTimerRef.current);
      docTimerRef.current = null;
    }
    const api = apiCtx.ref.current;
    const doc = docs.ref.current;
    if (!api || !doc) return docChainRef.current;
    const sig = docSigOf(doc);
    if (sig === docSigRef.current) return docChainRef.current;
    const apiId = api.id;
    const payload = {
      id: apiId,
      params: doc.params || [],
      bodyFields: doc.bodyFields || [],
      // 原样带字符串：空串才是「清空」——转成 null 会让界面清掉、库里留下的旧值不一致（WHTEST-1504）。
      bodyExample: doc.bodyExample,
      contentType: doc.contentType ?? '',
      summary: doc.summary || '',
      description: doc.description || '',
    };
    let savedOk = false;
    const chain = docChainRef.current
      .then(async () => {
        await write('apis/update', payload);
      })
      .then(() => {
        if (apiCtx.ref.current?.id === apiId) docSigRef.current = sig;
        docWarnShownRef.current = false;
        savedOk = true;
      })
      .catch((err: unknown) => {
        // 只读版本 / 网络错误：提示一次，等下一次编辑再试；失败绝不自动重排（WHTEST-1498）。
        if (!docWarnShownRef.current) {
          docWarnShownRef.current = true;
          message.error(resolveError(err));
        }
      })
      .finally(() => {
        // 保存成功且保存期间又有编辑：补排一次把最新值写下去（失败路径不做，等下一次编辑触发）。
        if (savedOk && apiCtx.ref.current && docs.ref.current && docSigOf(docs.ref.current) !== docSigRef.current) {
          scheduleDocSave();
        }
      });
    docChainRef.current = chain;
    return chain;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [message, scheduleDocSave]);

  /* ---------- 定义 / 文档（顶层视图模式） ---------- */

  const setMode = useCallback((mode: 'edit' | 'doc') => {
    if (mode === 'doc') {
      // 切走时 blur：路径框里的焦点不留在看不见的编辑器里（vanilla setMode 的口径）。
      const active = document.activeElement;
      if (active && editorHostRef.current?.contains(active)) (active as HTMLElement).blur?.();
    }
    setPaneMode(mode);
  }, []);

  /* ---------- 请求装载（vanilla setRequest 的受控版） ---------- */

  const applyRequest = useCallback(
    (incoming: unknown, doc: ApiDoc | null) => {
      const src = incoming && typeof incoming === 'object' ? (incoming as Record<string, unknown>) : {};
      const merged = normalizePayload({
        ...collectRequest(request.ref.current),
        ...src,
        // 旧草稿没有 pathParams / auth 字段：缺省按空 / 无认证处理，不能沿用上一个接口的值。
        ...(src.pathParams === undefined ? { pathParams: [] } : {}),
        ...(src.auth === undefined ? { auth: null } : {}),
      });
      // 载入即对齐路径行（vanilla setRequest → syncPathParams({fillExample: true})），
      // 空值用本次载入的文档示例补上。
      const next = { ...merged, pathParams: syncPathParams(merged.path, merged.pathParams, doc, { fillExample: true }) };
      request.set(next);
    },
    [request.set],
  );

  /** 载入统一后置操作（request.post 是唯一口径；旧草稿的两数组由后端读侧并档）。 */
  const setPostOps = useCallback(
    (raw: unknown) => {
      postOps.set(normalizePostOps(raw));
    },
    [postOps.set],
  );

  /* ---------- 编辑器改动入口（case 脏标 / 草稿去抖 / 预览重算） ---------- */

  const touchContent = useCallback(() => {
    if (caseCtx.ref.current) {
      if (!caseDirty.ref.current) caseDirty.set(true);
      return;
    }
    scheduleDraftSave();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caseDirty.set, scheduleDraftSave]);

  /* ---------- 退出接口 / 用例上下文 ---------- */

  const detach = useCallback(
    ({ save = true }: { save?: boolean } = {}): Promise<void> => {
      let flushed: Promise<void> = saveChainRef.current;
      if (save) {
        // 文档改动与请求草稿一起落地：两边都写完才算退出完成。
        flushed = Promise.all([flushDraftSave(), flushDocSave()]) as unknown as Promise<void>;
      } else {
        // save=false：接口已删除 / 项目已切换，那点草稿已经没有可写的去处。
        if (draftTimerRef.current !== null) {
          window.clearTimeout(draftTimerRef.current);
          draftTimerRef.current = null;
        }
        if (docTimerRef.current !== null) {
          window.clearTimeout(docTimerRef.current);
          docTimerRef.current = null;
        }
      }
      selectSeqRef.current += 1;
      caseSeqRef.current += 1;
      apiCtx.set(null);
      docs.set(null);
      caseCtx.set(null);
      caseDirty.set(false);
      caseSaving.set(false);
      caseName.set('');
      setNameInvalid(false);
      draftReadyRef.current = false;
      draftSigRef.current = '';
      docSigRef.current = '';
      // 保留此刻编辑器里的请求：之后只是临时请求，不再自动保存。
      return flushed;
    },
    [apiCtx.set, caseCtx.set, caseDirty.set, caseName.set, caseSaving.set, docs.set, flushDocSave, flushDraftSave],
  );

  /* ---------- 换项目 / 换版本范围 ---------- */

  const resetAll = useCallback(() => {
    void detach({ save: false });
    setAdHoc(false);
    setPaneMode('edit');
    applyRequest(emptyRequest(), null);
    postOps.set([]);
    viewer.set({ kind: 'empty' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [applyRequest, detach, postOps.set, viewer.set]);

  /* ---------- 接口上下文的数据模型（引用下拉按接口的版本取一次） ---------- */

  const loadModelList = useCallback(
    async (versionId: string, seq: number) => {
      if (!versionId) {
        apiModels.set([]);
        return;
      }
      try {
        const res = (await readVersion('models/list', versionId, { page: 1, page_size: 200 })) as {
          items?: unknown;
        } | null;
        if (seq !== selectSeqRef.current) return;
        const items = Array.isArray(res?.items) ? res.items : [];
        apiModels.set(
          items
            .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
            .map((item) => ({ id: str(item.id), name: str(item.name) }))
            .filter((item) => item.id),
        );
      } catch (err) {
        // 引用下拉取不到不拦调试：文档展开另有降级（内联类型兜底），这里提示一次即可。
        if (seq !== selectSeqRef.current) return;
        message.error(resolveError(err));
        apiModels.set([]);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [apiModels.set, message],
  );

  /* ---------- 载入接口（草稿优先，没有草稿按接口定义预填） ---------- */

  const showApi = useCallback(
    async (target: { kind: 'api'; apiId: string }): Promise<void> => {
      const seq = ++selectSeqRef.current;
      // 上一个接口的请求草稿与文档改动一起落地，再读新接口（切回同一个接口时读到的就是刚写下的最新值）。
      const flushed = Promise.all([flushDraftSave(), flushDocSave()]);
      caseCtx.set(null);
      caseDirty.set(false);
      caseSaving.set(false);
      caseSeqRef.current += 1;
      apiCtx.set({ id: target.apiId, code: '', name: '', method: '', path: '' });
      docs.set(null);
      draftReadyRef.current = false;
      draftSigRef.current = '';
      docSigRef.current = '';
      await flushed;
      const detailPromise = read('apis/get', { id: target.apiId }).then((res) => res as { item?: ApiDetail | null } | null);
      const draftPromise = read('debug/draft', { apiId: target.apiId }).then((res) => res as DraftState | null);
      const [detailSettled, draftSettled] = await Promise.allSettled([detailPromise, draftPromise]);
      if (seq !== selectSeqRef.current) return;
      const full = detailSettled.status === 'fulfilled' && detailSettled.value ? (detailSettled.value.item ?? null) : null;
      if (full && full.id) {
        apiCtx.set({
          id: str(full.id),
          code: str(full.code),
          name: str(full.name),
          method: str(full.method),
          path: str(full.path),
        });
      }
      if (draftSettled.status === 'rejected') message.error(resolveError(draftSettled.reason));
      const draftRes = draftSettled.status === 'fulfilled' ? draftSettled.value : null;
      const saved = draftRes && draftRes.item && typeof draftRes.item === 'object' ? draftRes.item : null;
      const doc = full ? docFromApi(full) : null;
      docSigRef.current = doc ? docSigOf(doc) : '';
      docs.set(doc);
      // 数据模型引用：新接口重置展开映射、换回引用下拉；字段行里的引用由下方 effect 取齐。
      docsVersionRef.current = str(full?.versionId);
      modelMap.set({});
      modelSeqRef.current += 1;
      void loadModelList(str(full?.versionId), seq);
      applyRequest(saved || requestFromApi(full || { id: target.apiId }), doc);
      setPostOps((saved as { post?: unknown } | null)?.post ?? []);
      viewer.set({ kind: 'empty' });
      draftReadyRef.current = true;
      draftSigRef.current = JSON.stringify([collectRequest(request.ref.current)]);
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [apiCtx.set, applyRequest, caseCtx.set, caseDirty.set, caseSaving.set, docs.set, flushDocSave, flushDraftSave, loadModelList, message, setPostOps, viewer.set],
  );

  /* 引用展开：文档字段行出现的 modelId 经 models/expand 一次取齐（编辑里新选的模型也走这里，
   * 缺的才取、取回并入映射；模型缺失的行在文档视图按内联类型文本降级，不整页报错）。 */
  const refIdsSig = collectModelIds(docs.value?.bodyFields).join(',');
  useEffect(() => {
    const version = docsVersionRef.current;
    const ids = refIdsSig ? refIdsSig.split(',') : [];
    if (!version || !ids.length) return;
    const missing = ids.filter((id) => !(id in modelMap.ref.current));
    if (!missing.length) return;
    const run = ++modelSeqRef.current;
    readVersion('models/expand', version, { ids: missing.join(',') })
      .then((res) => {
        if (run !== modelSeqRef.current) return;
        const models = (res as { models?: Record<string, ApiModelRow> } | null)?.models;
        if (models && typeof models === 'object') {
          modelMap.set({ ...modelMap.ref.current, ...models });
        }
      })
      .catch((err: unknown) => {
        // 展开取不到只提示一次（引用行已有内联类型兜底），不打断调试。
        if (run !== modelSeqRef.current) return;
        message.error(resolveError(err));
      });
    // modelMap.ref 是稳定引用（取回写回不触发重跑），只跟引用签名走。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refIdsSig]);

  /* ---------- 载入接口用例（内联编辑） ---------- */

  const showCase = useCallback(
    async (target: { kind: 'case'; caseId: string }): Promise<boolean | undefined> => {
      const seq = ++selectSeqRef.current;
      const flushed = Promise.all([flushDraftSave(), flushDocSave()]);
      caseSeqRef.current += 1;
      setMode('edit'); // 文档模式只对接口上下文有意义：选用例回编辑器（WHTEST-2000）
      apiCtx.set(null);
      docs.set(null);
      caseCtx.set({ id: target.caseId, apiId: '', name: '', testCase: null });
      caseDirty.set(false);
      caseSaving.set(false);
      draftReadyRef.current = false;
      draftSigRef.current = '';
      docSigRef.current = '';
      caseName.set('');
      setNameInvalid(false);
      // 先清掉上一个接口 / 用例的内容，避免加载期间右侧还显示旧的请求。
      applyRequest(emptyRequest(), null);
      setPostOps([]);
      viewer.set({ kind: 'empty' });
      await flushed;
      try {
        const res = (await read('tests/get', { id: target.caseId })) as { item?: CaseDetail | null } | null;
        if (seq !== selectSeqRef.current) return undefined;
        const full = res && res.item ? res.item : null;
        if (!full || !full.id) throw codedError('not_found', '');
        const testCase = full.testCase && typeof full.testCase === 'object' ? (full.testCase as LinkedTestCase) : null;
        caseCtx.set({ id: str(full.id), apiId: str(full.apiId), name: str(full.name), testCase });
        caseName.set(str(full.name));
        applyRequest(full.request || emptyRequest(), null);
        setPostOps((full.request as { post?: unknown } | null)?.post ?? []);
        viewer.set({ kind: 'empty' });
        caseDirty.set(false);
        return true;
      } catch (err) {
        if (seq !== selectSeqRef.current) return undefined;
        message.error(resolveError(err));
        detach({ save: false });
        return false;
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [apiCtx.set, applyRequest, caseCtx.set, caseDirty.set, caseName.set, caseSaving.set, detach, docs.set, flushDocSave, flushDraftSave, message, setPostOps, viewer.set],
  );

  /* ---------- 新建接口用例（带 apiId 时按接口定义预填请求） ---------- */

  const newCase = useCallback(
    async (seed: DebugPaneNewCaseSeed): Promise<void> => {
      // 父层进新建用例（openCreateCase）前已经 confirmLeave 过，这里不再重复弹窗。
      const flushed = Promise.all([flushDraftSave(), flushDocSave()]);
      const seq = ++selectSeqRef.current;
      caseSeqRef.current += 1;
      setMode('edit'); // 文档模式只对接口上下文有意义：新建用例回编辑器（WHTEST-2000）
      const apiId = str(seed.apiId);
      apiCtx.set(null);
      docs.set(null);
      caseCtx.set({ id: '', apiId, name: str(seed.name), testCase: null });
      caseDirty.set(Boolean(seed.dirty));
      caseSaving.set(false);
      draftReadyRef.current = false;
      draftSigRef.current = '';
      docSigRef.current = '';
      caseName.set(str(seed.name));
      setNameInvalid(false);
      applyRequest(seed.request || emptyRequest(), null);
      // 新建用例默认带一条「状态码=200」断言（WHTEST-2124）：让校验口径显式可见、可改可停；
      // 带 post 的 seed（保存为接口用例）照原样载入、不叠加。
      const seedPost = seed.request ? normalizePostOps(seed.request.post) : [];
      setPostOps(seedPost.length ? seedPost : [defaultAssertionOp()]);
      viewer.set({ kind: 'empty' });
      await flushed;
      if (seq !== selectSeqRef.current) return;
      let prefillRequest: Record<string, unknown> | null = seed.request ? { ...seed.request } : null;
      try {
        if (!prefillRequest && apiId) {
          const res = (await read('apis/get', { id: apiId })) as { item?: ApiDetail | null } | null;
          if (seq !== selectSeqRef.current) return;
          prefillRequest = requestFromApi(res && res.item ? res.item : { id: apiId });
        }
      } catch (err) {
        if (seq !== selectSeqRef.current) return;
        message.error(resolveError(err));
        caseCtx.set({ ...(caseCtx.ref.current as CaseContext), apiId: '' });
      }
      if (seq !== selectSeqRef.current) return;
      if (prefillRequest) applyRequest(prefillRequest, null);
      if (seed.focusName !== false) nameInputRef.current?.focus();
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [apiCtx.set, applyRequest, caseCtx.set, caseDirty.set, caseName.set, caseSaving.set, docs.set, flushDocSave, flushDraftSave, message, setPostOps, viewer.set],
  );

  /* ---------- 目标切换的装载入口 ---------- */

  const runTarget = useCallback(
    (target: Target): Promise<void> => {
      switch (target.kind) {
        case 'api':
          return showApi(target).then(() => undefined);
        case 'case':
          return showCase(target).then(() => undefined);
        case 'new-case':
          return newCase(target.seed);
        default:
          detach({ save: false });
          return Promise.resolve();
      }
    },
    [detach, newCase, showApi, showCase],
  );

  useEffect(() => {
    const target = targetRef.current;
    const key = targetKeyOf(target);
    if (loadedKeyRef.current === key) return;
    loadedKeyRef.current = key;
    void runTarget(target).catch((err: unknown) => message.error(resolveError(err)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targetKey]);

  /** 父层切行的目标同步：哪个 prop 变了就切到哪个上下文（seed 优先于用例优先于接口）。 */
  const propsApiId = props.apiId || '';
  const propsCaseId = props.caseId || '';
  const propsSeed = props.newCaseSeed ?? null;
  const propsSeedKey = propsSeed ? JSON.stringify(propsSeed) : '';
  const seenRef = useRef({ apiId: '', caseId: '', seedKey: '' });
  useEffect(() => {
    const prev = seenRef.current;
    const seedChanged = propsSeedKey !== prev.seedKey;
    const caseChanged = propsCaseId !== prev.caseId;
    const apiChanged = propsApiId !== prev.apiId;
    prev.apiId = propsApiId;
    prev.caseId = propsCaseId;
    prev.seedKey = propsSeedKey;
    if (propsSeedKey && seedChanged) {
      applyTarget({ kind: 'new-case', seed: propsSeed as DebugPaneNewCaseSeed });
      return;
    }
    if (caseChanged) {
      if (propsCaseId) {
        // 新建用例保存成功后父层把选中切到这条用例：上下文就是刚保存的那条，原地收编、不重取。
        const cs = caseCtx.ref.current;
        if (targetRef.current.kind === 'new-case' && cs && cs.id && cs.id === propsCaseId) {
          adoptTarget({ kind: 'case', caseId: propsCaseId });
          return;
        }
        applyTarget({ kind: 'case', caseId: propsCaseId });
      } else if (propsApiId) applyTarget({ kind: 'api', apiId: propsApiId });
      else applyTarget({ kind: 'none' });
      return;
    }
    if (apiChanged) {
      if (propsApiId) applyTarget({ kind: 'api', apiId: propsApiId });
      else applyTarget({ kind: 'none' });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [propsApiId, propsCaseId, propsSeedKey, applyTarget]);

  /* ---------- 范围 / 环境联动 ---------- */

  const scopeRef = useRef(`${host.scopePref}|${host.versionId}`);
  useEffect(() => {
    const sig = `${host.scopePref}|${host.versionId}`;
    if (scopeRef.current === sig) return;
    scopeRef.current = sig;
    // 版本范围变了：退出接口 / 用例上下文（草稿写回当前项目仍有效），已填的请求留着当临时请求。
    void detach({ save: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host.scopePref, host.versionId]);

  const projectRef = useRef(host.projectId);
  useEffect(() => {
    if (projectRef.current === host.projectId) return;
    projectRef.current = host.projectId;
    // 调试台里的请求跟项目走：换项目时清空（草稿已经写不回旧项目，别发注定失败的保存）。
    resetAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host.projectId]);

  const envIdRef = useRef('');
  useEffect(() => {
    const id = envs.selectedEnv?.id ?? '';
    if (envIdRef.current === id) return;
    envIdRef.current = id;
    // 环境由页头下拉切换：URL 前缀由渲染直接跟随，无需重算。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [envs.selectedEnv]);

  useEffect(
    () => () => {
      if (draftTimerRef.current !== null) window.clearTimeout(draftTimerRef.current);
      if (docTimerRef.current !== null) window.clearTimeout(docTimerRef.current);
    },
    [],
  );

  /* ---------- 校验并保存当前接口用例 ---------- */

  const saveCase = useCallback(async (): Promise<void> => {
    const cs = caseCtx.ref.current;
    if (!cs || caseSaving.ref.current) return;
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    const name = caseName.ref.current.trim();
    if (!cs.testCase && !name) {
      setNameInvalid(true);
      nameInputRef.current?.focus();
      message.error(t.nameRequired);
      return;
    }
    const requestPayload = collectRequest(request.ref.current);
    if (!requestPayload.path) {
      editorRef.current?.flagPathInvalid();
      editorRef.current?.focusPath();
      message.error(t.pathRequired);
      return;
    }
    if (!editorRef.current?.isBodyValid()) {
      editorRef.current?.focusBody();
      message.error(t.jsonInvalid);
      return;
    }
    const ruleError = editorRef.current?.validateRules() ?? '';
    if (ruleError) {
      message.error(ruleError);
      return;
    }
    const isCreate = !cs.id;
    if (isCreate && !cs.apiId) {
      // 接口用例必须挂接口（WHTEST-1959）：新建时没有接口上下文就先在栏上选归属接口。
      message.error(t.debugPickApiRequired);
      return;
    }
    // 统一后置操作随 request.post 保存；顶层两数组送派生副本（后端以 post 为准）。
    const payload: Record<string, unknown> = {
      request: requestPayload,
      assertions: assertionsOfOps(requestPayload.post),
      extracts: extractsOfOps(requestPayload.post),
    };
    if (!cs.testCase) payload.name = name;
    if (isCreate) payload.apiId = cs.apiId || null;
    caseSaving.set(true);
    const seq = caseSeqRef.current;
    try {
      const res = (await write(
        isCreate ? 'tests/create' : 'tests/update',
        isCreate ? payload : { id: cs.id, ...payload },
      )) as { item?: CaseDetail | null } | null;
      if (seq !== caseSeqRef.current || !caseCtx.ref.current) return;
      const item = res && res.item ? res.item : null;
      message.success(t.saved);
      const itemTestCase = item && item.testCase && typeof item.testCase === 'object' ? (item.testCase as LinkedTestCase) : null;
      if (item && item.id) {
        caseCtx.set({
          id: str(item.id),
          apiId: str(item.apiId) || cs.apiId,
          name: str(item.name) || cs.name,
          testCase: itemTestCase,
        });
        if (!itemTestCase) caseName.set(str(item.name) || cs.name);
      }
      caseDirty.set(false);
      caseSaving.set(false);
      propsRef.current.onWrite();
      propsRef.current.onSavedCase(item && item.id ? str(item.id) : cs.id, isCreate);
    } catch (err) {
      if (seq !== caseSeqRef.current) return;
      message.error(resolveError(err));
    } finally {
      if (seq === caseSeqRef.current) caseSaving.set(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [caseCtx.ref, caseName.ref, caseSaving.ref, caseSaving.set, caseCtx.set, caseDirty.set, caseName.set, message, request.ref, t]);

  /* ---------- 发送 ---------- */

  const send = useCallback(async (): Promise<void> => {
    if (sending.ref.current) return;
    const requestPayload = collectRequest(request.ref.current);
    if (!requestPayload.path) {
      editorRef.current?.flagPathInvalid();
      editorRef.current?.focusPath();
      message.error(t.pathRequired);
      return;
    }
    const ruleError = editorRef.current?.validateRules() ?? '';
    if (ruleError) {
      message.error(ruleError);
      return;
    }
    // 统一后置操作随 request.post 发送（后端按列表顺序执行断言 / 提取与钩子）。
    const assertionRows = assertionsOfOps(requestPayload.post);
    const extractRows = extractsOfOps(requestPayload.post);
    sending.set(true);
    viewer.set({ kind: 'pending' });
    const seq = ++sendSeqRef.current;
    try {
      const env = envRef.current;
      const nodeId = nodeIdRef.current;
      // 环境只由页头下拉决定：选了环境带 environmentId，没选则按「不使用环境」直接发完整地址。
      // 跳过 TLS 证书校验随环境配置走（宿主按 environmentId 注入），调试台不再有独立开关。
      // 调试接口定义时带上 apiId：后端拿到 HTTP 响应后把接口标成「已测试」（连不上不算）。
      const res = (await projectWrite('debug/send', {
        ...(env ? { environmentId: env.id } : { noEnvironment: true }),
        ...(nodeId ? { nodeId } : {}),
        ...(apiCtx.ref.current ? { apiId: apiCtx.ref.current.id } : {}),
        request: requestPayload,
        ...(assertionRows.length ? { assertions: assertionRows } : {}),
        ...(extractRows.length ? { extracts: extractRows } : {}),
      })) as SendResult | null;
      if (seq !== sendSeqRef.current) return;
      const apiId = apiCtx.ref.current?.id;
      if (apiId && res && !res.error) {
        // 树行当场置为已测试（后端也落了库；本地先改，下一次整表加载照常对账）。
        propsRef.current.onApiTested?.(apiId);
        propsRef.current.onWrite();
      }
      viewer.set({ kind: 'result', result: (res && typeof res === 'object' ? res : {}) as SendResult });
    } catch (err) {
      if (seq !== sendSeqRef.current) return;
      // 没权限（403）、被出网策略拦截、地址不合法：都写在响应区里，比一闪而过的提示清楚。
      viewer.set({ kind: 'error', message: resolveError(err) });
    } finally {
      if (seq === sendSeqRef.current) sending.set(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [apiCtx.ref, message, props, request.ref, sending.ref, sending.set, t, viewer.set]);

  /* ---------- 保存为接口用例 / 退出 ---------- */

  const saveAsTest = useCallback(() => {
    if (caseCtx.ref.current) return;
    if (!canWriteLibrary()) {
      message.error(t.versionRequired);
      return;
    }
    const requestPayload = collectRequest(request.ref.current);
    // 「保存为接口用例」在右侧直接进入新建用例模式：带着此刻编辑器里的请求（统一后置操作
    // 随 request.post 一起），正在调试某个接口时把接口一起带上；点右侧「保存」才真正创建。
    const seed: DebugPaneNewCaseSeed = {
      request: requestPayload,
      name: requestPayload.path ? `${requestPayload.method} ${requestPayload.path}`.slice(0, 120) : '',
      apiId: apiCtx.ref.current?.id || '',
      dirty: true,
    };
    applyTarget({ kind: 'new-case', seed });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [applyTarget, caseCtx.ref, message, request.ref, t]);

  const onDetachClick = useCallback(async () => {
    if (!(await confirmLeave())) return;
    void flushDraftSave();
    void flushDocSave();
    setMode('edit'); // 文档模式只对接口上下文有意义：退出接口回编辑器（WHTEST-2014）
    setAdHoc(false);
    propsRef.current.onDetach?.();
    applyTarget({ kind: 'none' });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [applyTarget, confirmLeave, flushDocSave, flushDraftSave]);

  const onPaneKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        void send();
      }
    },
    [send],
  );

  /* ---------- handle：父层切行前确认 / 编辑抽屉保存后同步 ---------- */

  useImperativeHandle(
    ref,
    (): DebugPaneHandle => ({
      confirmLeave: () => confirmLeave(),
      updateApi: (item: DebugApiUpdate) => {
        const api = apiCtx.ref.current;
        if (!item || !api || item.id !== api.id) return;
        apiCtx.set({
          ...api,
          code: str(item.code),
          name: str(item.name),
          method: str(item.method),
          path: str(item.path),
        });
        if (Object.prototype.hasOwnProperty.call(item, 'params')) {
          const doc = docFromApi(item as ApiDetail);
          docSigRef.current = docSigOf(doc);
          docs.set(doc);
        }
      },
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [apiCtx.ref, apiCtx.set, confirmLeave, docs.set, props],
  );

  // 新建用例缺接口上下文：拉接口候选供归属下拉（WHTEST-1959）。每次表单出现 / 换版本
  // 都重拉（WHTEST-1983）：一次性加载失败静默为空、换版本不刷新都会让下拉不可用。
  const needApiPick = Boolean(caseCtx.value && !caseCtx.value.id);  // 树内入口带 apiId 也要候选（WHTEST-2024）
  useEffect(() => {
    if (!needApiPick) return;
    let stale = false;
    void (async () => {
      try {
        const res = (await read('apis/list', { all: true })) as { items?: unknown; total?: unknown } | null;
        if (stale) return;
        const rows = (Array.isArray(res?.items) ? res.items : []).filter(
          (item): item is PickApiOption =>
            Boolean(item) && typeof item === 'object' && str((item as PickApiOption).id) !== '',
        );
        setPickApiRows(rows);
        const total = Number(res?.total) || 0;
        setPickApiCapped(rows.length < total ? total : 0);
      } catch {
        if (stale) return;
        setPickApiRows([]);
        setPickApiCapped(0);
        message.warning(t.loadFailed);
      }
    })();
    return () => {
      stale = true;
    };
  }, [needApiPick, host.versionId]);

  /* ---------- 渲染 ---------- */

  const cs = caseCtx.value;
  const api = apiCtx.value;
  const env = envs.selectedEnv;
  const urlPrefix = str(env?.baseUrl);
  const pathPlaceholder = env ? t.pathPlaceholderEnv : t.pathPlaceholderFull;
  const canWriteNow = canWriteLibrary();

  if (!cs && !api && !adHoc) {
    return (
      <section className="at-workbench" aria-label={t.tabDebug}>
        {confirmDialog}
        <EmptyData
          variant="plain"
          module="default"
          title={t.debugEmptyTitle}
          description={t.debugEmptyDesc}
        >
          <Button
            type="primary"
            icon={<AppIcon icon={Plus} size={14} />}
            disabled={!canWriteNow}
            onClick={() => props.onCreateApi?.()}
          >
            {t.newApi}
          </Button>
          <Button
            icon={<AppIcon icon={FileText} size={14} />}
            disabled={!canWriteNow}
            onClick={() => props.onCreateCase?.()}
          >
            {t.newTest}
          </Button>
          <Button
            icon={<AppIcon icon={Upload} size={14} />}
            disabled={!canWriteNow}
            onClick={() => props.onImport?.()}
          >
            {t.importApis}
          </Button>
          <Button
            variant="text"
            color="default"
            icon={<AppIcon icon={Send} size={14} />}
            onClick={() => setAdHoc(true)}
          >
            {t.debugAdHoc}
          </Button>
        </EmptyData>
      </section>
    );
  }

  const contextNode = cs ? (
    <div className="at-wb-context">
      <span className="at-wb-overline">{cs.id ? t.debugCaseLabel : t.debugNewCaseLabel}</span>
      <Input
        ref={nameInputRef}
        className="at-wb-name-input"
        maxLength={200}
        autoComplete="off"
        aria-label={t.colName}
        status={nameInvalid ? 'error' : undefined}
        placeholder={t.debugCaseNamePlaceholder}
        disabled={Boolean(cs.testCase)}
        value={caseName.value}
        onChange={(e) => {
          caseName.set(e.target.value);
          if (nameInvalid) setNameInvalid(false);
          if (!caseDirty.ref.current) caseDirty.set(true);
        }}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.nativeEvent.isComposing) return;
          e.preventDefault();
          void saveCase();
        }}
      />
      {!cs.id ? (
        <Select
          style={{ minWidth: 200 }}
          showSearch
          value={cs.apiId || undefined}
          placeholder={t.debugPickApiPlaceholder}
          aria-label={t.debugPickApiPlaceholder}
          optionFilterProp="search"
          options={[
            ...(cs.apiId && !pickApiRows.some((item) => str(item.id) === cs.apiId)
              ? [{ value: cs.apiId, label: cs.apiId, search: cs.apiId }]
              : []),
            ...pickApiRows.map((item) => ({
              value: item.id,
              label: `${str(item.method).toUpperCase()} ${str(item.name)}`.trim(),
              search: `${str(item.module)} ${str(item.method)} ${str(item.name)} ${str(item.path)}`.toLowerCase(),
            })),
            ...(pickApiCapped
              ? [{ value: '__capped__', disabled: true, label: t.listTruncated(pickApiCapped) }]
              : []),
          ]}
          onChange={(value) => {
            const current = caseCtx.ref.current;
            if (current) caseCtx.set({ ...current, apiId: String(value) });
          }}
        />
      ) : null}
      <span className="at-wb-hint">
        {!cs.id ? t.debugNewCaseHint : caseDirty.value ? t.debugCaseDirtyHint : t.debugCaseHint}
      </span>
    </div>
  ) : api ? (
    <div className="at-wb-context">
      <span className="at-wb-overline">{t.debugSelectedLabel}</span>
      <span className="at-code">{api.code}</span>
      <span className="at-wb-name at-ellipsis" title={api.name}>
        {api.name}
      </span>
      <span className="at-wb-hint">{t.debugDraftHint}</span>
    </div>
  ) : (
    <div className="at-wb-context">
      <span className="at-wb-overline">{t.debugAdHoc}</span>
      <span className="at-wb-hint">{t.debugAdHocHint}</span>
    </div>
  );

  const sendButton = (
    <Button
      type="primary"
      className="at-url-send"
      icon={<AppIcon icon={Send} size={14} />}
      loading={sending.value}
      disabled={sending.value}
      onClick={() => void send()}
    >
      {sending.value ? t.sending : t.send}
    </Button>
  );

  const headActions = cs ? (
    <>
      {cs.id ? (
        <Tooltip title={t.actionDelete}>
          <Button
            variant="text"
            color="danger"
            icon={<AppIcon icon={Trash2} size={16} />}
            aria-label={t.actionDelete}
            disabled={!canWriteNow}
            onClick={() => props.onDeleteCase?.()}
          />
        </Tooltip>
      ) : null}
      <Button
        type="primary"
        icon={<AppIcon icon={FileText} size={14} />}
        loading={caseSaving.value}
        disabled={caseSaving.value}
        onClick={() => void saveCase()}
      >
        {t.save}
      </Button>
      <Tooltip title={t.debugCloseCase}>
        <Button
          variant="text"
          color="default"
          icon={<AppIcon icon={X} size={16} />}
          aria-label={t.debugCloseCase}
          onClick={() => void onDetachClick()}
        />
      </Tooltip>
    </>
  ) : api ? (
    <>
      <Tooltip title={t.editApi}>
        <Button
          variant="text"
          color="default"
          icon={<AppIcon icon={Pencil} size={16} />}
          aria-label={t.editApi}
          onClick={() => props.onEditApi(api.id)}
        />
      </Tooltip>
      <Button
        icon={<AppIcon icon={FileText} size={14} />}
        disabled={!canWriteNow}
        title={canWriteNow ? undefined : t.saveAsTestNeedsApi}
        onClick={() => saveAsTest()}
      >
        {t.saveAsTest}
      </Button>
      <Tooltip title={t.debugDetach}>
        <Button
          variant="text"
          color="default"
          icon={<AppIcon icon={X} size={16} />}
          aria-label={t.debugDetach}
          onClick={() => void onDetachClick()}
        />
      </Tooltip>
    </>
  ) : (
    <>
      <Button
        icon={<AppIcon icon={FileText} size={14} />}
        disabled
        title={t.saveAsTestNeedsApi}
      >
        {t.saveAsTest}
      </Button>
      <Tooltip title={t.close}>
        <Button
          variant="text"
          color="default"
          icon={<AppIcon icon={X} size={16} />}
          aria-label={t.close}
          onClick={() => void onDetachClick()}
        />
      </Tooltip>
    </>
  );

  const modeOptions = [
    { value: 'edit' as const, label: t.debugModeEdit },
    { value: 'doc' as const, label: t.debugModeDoc, disabled: !api, tooltip: api ? undefined : t.debugDocApiOnly },
  ];

  return (
    <section className="at-workbench" aria-label={t.tabDebug} onKeyDown={onPaneKeyDown}>
      {confirmDialog}
      <header className="at-wb-head">
        {contextNode}
        <div className="at-wb-actions">{headActions}</div>
      </header>
      <div className="at-wb-body">
        <section className="at-pane">
          <div className="at-pane-head">
            <Segmented<'edit' | 'doc'>
              aria-label={t.debugModeLabel}
              value={paneMode}
              options={modeOptions}
              onChange={(next) => setMode(next)}
            />
          </div>
          <div className="at-pane-body">
            <div className="at-wb-editor-host" ref={editorHostRef} hidden={paneMode !== 'edit'}>
              <RequestEditor
                ref={editorRef}
                value={request.value}
                onChange={(next) => {
                  request.set(next);
                  touchContent();
                }}
                docs={docs.value}
                docEditable
                onDocChange={(next) => {
                  docs.set(next);
                  scheduleDocSave();
                }}
                postOps={postOps.value}
                onPostOpsChange={(next) => {
                  postOps.set(next);
                  request.set({ ...request.ref.current, post: next });
                  touchContent();
                }}
                urlPrefix={urlPrefix}
                pathPlaceholder={pathPlaceholder}
                urlActions={sendButton}
                models={apiModels.value}
                modelMap={modelMap.value}
              />
            </div>
            <div className="at-wb-doc-host" hidden={paneMode !== 'doc'}>
              <ApiDocView doc={docs.value} context={api} modelMap={modelMap.value} />
            </div>
          </div>
        </section>
        <section className="at-pane at-pane--response">
          <ResponseViewer state={viewer.value} lang={host.lang} />
        </section>
      </div>
    </section>
  );
});

/** 预览请求体的展示块（能解析成 JSON 就美化上色；vanilla bodyBlockHtml({pretty: true})）。 */
function bodyBlockNode(body: unknown): React.ReactNode {
  return bodyBlockNodes(body, { pretty: true }).node;
}
