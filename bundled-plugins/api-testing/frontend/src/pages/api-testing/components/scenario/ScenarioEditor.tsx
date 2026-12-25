/**
 * 场景用例主视图编辑器（替代原 780px 侧边抽屉）：步骤要展示 / 编辑的信息太多，且要像
 * 接口页一样有调试台（发送 + 响应查看），侧边抽屉放不下。
 *
 * 布局：顶部基础信息条（返回 / 名称 / 关联用例 / 失败策略 / 保存），下方左右分栏——
 * 左列步骤列表（启停 / 序号 / 名称 / 方法 + 路径 / 上移下移 / 删除，点击选中），
 * 右侧是选中步骤的详情：源信息行（类型徽标 + 源名称 + 「同步」按钮）+ RequestEditor +
 * 发送 / 响应查看（与接口页同一套组件）。
 *
 * 步骤模型（Apifox 语义）：步骤配置是从源拉取的独立副本（request 落在步骤上），改副本
 * 不影响源；「同步」按参数名回源合并（stepSync）。纯引用步骤（存量 itemIds 时代的行）
 * 在详情里首次编辑时物化成副本；从未打开过的步骤保持引用语义原样保存。
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Button, Checkbox, Dropdown, Form, Input, Select, Spin } from 'antd';
import type { FormProps, MenuProps } from 'antd';
import {
  AlertTriangle,
  ArrowDown,
  ArrowLeft,
  ArrowUp,
  Clock,
  FileCode2,
  FileSpreadsheet,
  FileText,
  List,
  Plus,
  RefreshCcw,
  Send,
  Upload,
  X,
} from 'lucide-react';
import { useHost } from '../../../../hooks/useHost';
import { usePluginModalMask } from '../../../../hooks/usePluginModalMask';
import { useEnvs } from '../../../../hooks/useEnvs';
import { getCopy } from '../../../../i18n';
import {
  canWriteLibrary,
  codedError,
  fileToBase64,
  prepare,
  projectWrite,
  read,
  resolveError,
  write,
} from '../../../../api';
import { MAX_DATASET_FILE_BYTES, SEARCH_DEBOUNCE_MS } from '../../../../constants';
import { uid } from '../../../../utils/format';
import { AppDialog } from '../../../../components/AppDialog';
import { AppForm, AppFormItem } from '../../../../components';
import { AppSearch } from '../../../../components/search';
import { AppUpload } from '../../../../components/upload';
import { EmptyData } from '../../../../components/empty';
import { useConfirmAction } from '../../../../components/ConfirmDialog';
import { AppIcon } from '../../../../components/icon/AppIcon';
import { MethodBadge } from '../../../../components/badges';
import { CaseChangeMark, Pill, caseChangeOf, caseRefClass } from '../../../../components/badges';
import { strOf } from '../casepicker/caseGroups';
import { PickApiDialog } from '../ApiTreeDialogs';
import { normalizeModules, type ApiRow } from '../apiTreeModel';
import { buildCasePickTree, type PickCaseRow } from '../picktree/pickTreeModel';
import { PickTree } from '../picktree/PickTree';
import { RequestEditor } from '../request-editor/RequestEditor';
import type { RequestEditorHandle } from '../request-editor/RequestEditor';
import { ResponseViewer } from '../request-editor/ResponseViewer';
import type { ResponseViewerProps } from '../request-editor/ResponseViewer';
import type { SendResult } from '../request-editor/types';
import { isMultipartContentType, multipartBodyFromDefinition } from '../request-editor/multipart';
import {
  assertionsOfOps,
  collectRequest,
  defaultAssertionOp,
  emptyRequest,
  extractsOfOps,
  normalizePayload,
  normalizePostOps,
} from '../request-editor/rules';
import { normalizeScenarioDataset } from './dataset';
import { syncStepRequest } from './stepSync';
import type {
  LinkedTestCase,
  PostOp,
  RequestPayload,
  ScenarioDataset,
} from '../../../../types';

const str = (value: unknown): string => (value === null || value === undefined ? '' : String(value));

/** 接口定义 → 请求副本（与 DebugPane 的 requestFromApi 同口径；api 步骤 / 同步共用）。 */
export function requestFromApiDef(api: Record<string, unknown> | null): RequestPayload {
  const params = Array.isArray(api?.params) ? (api?.params as unknown[]) : [];
  const pick = (where: string) =>
    params
      .filter((p): p is Record<string, unknown> => Boolean(p) && typeof p === 'object')
      .filter((p) => str(p.in) === where && str(p.name).trim())
      .map((p) => ({ id: uid('kv'), key: str(p.name).trim(), value: str(p.example), enabled: true }));
  const body = str(api?.bodyExample);
  const contentTypeRaw = str(api?.contentType);
  const contentType = contentTypeRaw.toLowerCase();
  let bodyType: RequestPayload['bodyType'] = 'none';
  let bodyValue = body;
  if (isMultipartContentType(contentTypeRaw)) {
    bodyType = 'multipart';
    bodyValue = multipartBodyFromDefinition(body);
  } else if (body) {
    if (contentType.includes('json')) bodyType = 'json';
    else if (contentType.includes('x-www-form-urlencoded')) bodyType = 'form';
    else bodyType = 'raw';
  }
  return normalizePayload({
    method: str(api?.method).toUpperCase() || 'GET',
    path: str(api?.path),
    contentType: str(api?.contentType),
    query: pick('query'),
    headers: pick('header'),
    pathParams: pick('path'),
    bodyType,
    body: bodyType === 'none' ? '' : bodyValue,
  });
}

/** 步骤草稿：request 在即「副本」（改它不影响源）；无 request 的 case 步骤是纯引用。 */
interface StepDraft {
  id: string;
  kind: 'case' | 'api' | 'wait';
  enabled: boolean;
  itemId?: string;
  apiId?: string;
  ms?: number;
  name?: string;
  request?: RequestPayload;
  source: { code: string; name: string; method: string; path: string } | null;
  missing?: boolean;
}

interface ScenarioDetail {
  id?: unknown;
  name?: unknown;
  description?: unknown;
  failureStrategy?: unknown;
  testCase?: unknown;
  steps?: unknown;
  itemIds?: unknown;
  dataset?: unknown;
  updatedAt?: unknown;
}

interface StepDraftRequest {
  id: string;
  name?: string;
  method?: string;
  path?: string;
  request?: unknown;
  extracts?: unknown;
  testCase?: { code?: unknown } | null;
}

export interface ScenarioEditorProps {
  scenarioId: string;
  onClose: () => void;
  afterWrite: () => void;
  reload: () => void;
}

interface ScenarioFormValues {
  name: string;
  description: string;
  stopOnFail: boolean;
}

export function ScenarioEditor({ scenarioId, onClose, afterWrite, reload }: ScenarioEditorProps) {
  const host = useHost();
  const t = getCopy(host.lang);
  const envs = useEnvs();
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();

  const [loading, setLoading] = useState(false);
  const [form] = Form.useForm<ScenarioFormValues>();
  const [dataset, setDataset] = useState<ScenarioDataset | null>(null);
  const [datasetBusy, setDatasetBusy] = useState(false);
  const datasetSeqRef = useRef(0);
  const [testCase, setTestCase] = useState<LinkedTestCase | null>(null);
  const [steps, setSteps] = useState<StepDraft[]>([]);
  const [selectedId, setSelectedId] = useState('');
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [apiPickOpen, setApiPickOpen] = useState(false);
  const [apiRows, setApiRows] = useState<ApiRow[]>([]);
  const [casePickOpen, setCasePickOpen] = useState(false);
  usePluginModalMask(casePickOpen); // 普通挑选浮层蒙版留在 iframe 内；最大化时经桥通知宿主
  const [caseSearch, setCaseSearch] = useState('');
  const [caseRows, setCaseRows] = useState<PickCaseRow[]>([]);
  const [caseModules, setCaseModules] = useState<string[]>([]);
  const [caseLoading, setCaseLoading] = useState(false);
  // 用例挑选树（WHTEST-2357）：搜索词落定值（搜索态全展开）+ 显式展开的目录集合（默认收起）。
  const [caseKeyword, setCaseKeyword] = useState('');
  const [caseDirExpanded, setCaseDirExpanded] = useState<ReadonlySet<string>>(new Set());
  // 挑选列表触顶提示（全量拉取上限 2000，WHTEST-1960）：非 0 = 命中总数、只列了前 2000。
  const [apiPickCapped, setApiPickCapped] = useState(0);
  const [casePickCapped, setCasePickCapped] = useState(0);
  const sending = useRef(false);
  const sendStepIdRef = useRef('');
  const [viewer, setViewer] = useState<ResponseViewerProps['state']>({ kind: 'empty' });
  const editorRef = useRef<RequestEditorHandle | null>(null);
  const seqRef = useRef(0);
  const caseSeqRef = useRef(0);
  const searchTimerRef = useRef<number | null>(null);
  const caseCacheRef = useRef(new Map<string, StepDraftRequest>());
  /** 纯引用步骤点开后的源配置预览（不落 steps：首次编辑才物化成副本，WHTEST-1954）。 */
  const [previews, setPreviews] = useState(new Map<string, { request: RequestPayload; source: StepDraft['source'] }>());
  const selectedIdRef = useRef('');

  const readOnly = !canWriteLibrary();
  const selected = useMemo(() => steps.find((step) => step.id === selectedId) || null, [steps, selectedId]);
  /** 详情视图：纯引用步骤用点开时的源配置预览（steps 里仍无 request，首次编辑才物化）。 */
  const selectedView = useMemo(() => {
    if (!selected || selected.request) return selected;
    const preview = previews.get(selected.id);
    return preview ? { ...selected, request: preview.request, source: selected.source || preview.source } : selected;
  }, [selected, previews]);

  /* ---------- 装载 ---------- */

  const hydrateSource = useCallback(
    async (draft: StepDraft, seq: number): Promise<StepDraft> => {
      if (draft.kind === 'wait') return draft;
      const sourceId = draft.itemId || draft.apiId || '';
      if (!sourceId) return { ...draft, missing: true };
      try {
        if (draft.kind === 'case') {
          const cached = caseCacheRef.current.get(sourceId);
          const item = cached || (((await read('tests/get', { id: sourceId })) as { item?: StepDraftRequest } | null)?.item ?? null);
          if (item && item.id) caseCacheRef.current.set(sourceId, item);
          if (!item) {
            // 源不在 / 瞬时拉取失败：带副本的步骤以副本为准不标已删除（WHTEST-2050）；
            // 纯引用步骤不标 missing（瞬时失败可点开重试，WHTEST-2041）。
            return draft;
          }
          const tc = (item.testCase && typeof item.testCase === 'object' ? item.testCase : null) as { code?: unknown } | null;
          return {
            ...draft,
            name: draft.name || str(item.name),
            source: { code: str(tc?.code), name: str(item.name), method: str(item.method), path: str(item.path) },
          };
        }
        const res = (await read('apis/get', { id: sourceId })) as { item?: Record<string, unknown> } | null;
        const item = res?.item ?? null;
        if (!item) return draft; // 接口已删 / 拉取失败：副本步骤照常（WHTEST-2050/2041）
        return {
          ...draft,
          name: draft.name || str(item.name),
          source: { code: str(item.code), name: str(item.name), method: str(item.method), path: str(item.path) },
        };
      } catch {
        // 瞬时失败不标「已删除」（WHTEST-2041）：点开步骤会重取源信息。
        if (seq !== seqRef.current) return draft;
        return draft;
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );

  useEffect(() => {
    const seq = ++seqRef.current;
    form.resetFields();
    setDataset(null);
    setDatasetBusy(false);
    datasetSeqRef.current += 1;
    setTestCase(null);
    setSteps([]);
    setSelectedId('');
    selectedIdRef.current = '';
    setSaving(false);
    setDirty(false);
    setViewer({ kind: 'empty' });
    caseCacheRef.current.clear();
    setPreviews(new Map());
    caseSeqRef.current += 1;
    setCasePickOpen(false);
    setCaseRows([]);
    setCaseModules([]);
    setCaseSearch('');
    setCaseKeyword('');
    setCaseDirExpanded(new Set());
    if (!scenarioId) return;
    setLoading(true);
    void (async () => {
      try {
        const res = (await read('scenarios/get', { id: scenarioId })) as { item?: ScenarioDetail } | null;
        if (seq !== seqRef.current) return;
        const item = res?.item ?? null;
        if (!item) throw codedError('not_found', '');
        const tc = (item.testCase && typeof item.testCase === 'object' ? item.testCase : null) as LinkedTestCase | null;
        setTestCase(tc);
        form.setFieldsValue({
          name: str(item.name),
          description: str(item.description),
          stopOnFail: str(item.failureStrategy) === 'stop',
        });
        setDataset(normalizeScenarioDataset(item.dataset));
        const raw = Array.isArray(item.steps) ? (item.steps as Array<Record<string, unknown>>) : [];
        const drafts: StepDraft[] = raw.map((step) => {
          const kind = step.type === 'wait' ? 'wait' : step.type === 'api' ? 'api' : 'case';
          const requestRaw = step.request;
          return {
            id: str(step.id) || uid('st'),
            kind,
            enabled: step.enabled !== false,
            itemId: str(step.itemId) || undefined,
            apiId: str(step.apiId) || undefined,
            ms: kind === 'wait' ? Math.floor(Number(step.ms)) || 1000 : undefined,
            name: str(step.name) || undefined,
            request:
              requestRaw && typeof requestRaw === 'object'
                ? normalizePayload({ ...(requestRaw as Record<string, unknown>), post: normalizePostOps((requestRaw as { post?: unknown }).post) })
                : undefined,
            source: null,
          };
        });
        setSteps(drafts);
        const hydrated = await Promise.all(drafts.map((draft) => hydrateSource(draft, seq)));
        if (seq !== seqRef.current) return;
        setSteps(hydrated);
      } catch (err) {
        if (seq !== seqRef.current) return;
        const msg = resolveError(err);
        if (msg) message.error(msg);
        onClose();
      } finally {
        if (seq === seqRef.current) setLoading(false);
      }
    })();
    return () => {
      seqRef.current += 1;
      datasetSeqRef.current += 1;
      if (searchTimerRef.current !== null) window.clearTimeout(searchTimerRef.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scenarioId]);

  /* ---------- 草稿改动 ---------- */

  const touch = useCallback(() => setDirty(true), []);

  const uploadDataset = async (chosen: File | null | undefined) => {
    if (!chosen) return;
    if (chosen.size > MAX_DATASET_FILE_BYTES) {
      message.error(t.datasetTooLarge);
      return;
    }
    const seq = ++datasetSeqRef.current;
    setDatasetBusy(true);
    try {
      const contentBase64 = await fileToBase64(chosen);
      const res = (await prepare('scenarios/parse-dataset', {
        filename: chosen.name || 'dataset.csv',
        contentBase64,
      })) as { dataset?: unknown } | null;
      if (seq !== datasetSeqRef.current) return;
      const parsed = normalizeScenarioDataset(res?.dataset);
      if (!parsed) throw codedError('invalid_input', 'CSV 数据集解析结果为空。');
      setDataset(parsed);
      touch();
      message.success(t.datasetLoaded(parsed.rows.length, parsed.columns.length));
    } catch (err) {
      if (seq !== datasetSeqRef.current) return;
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      if (seq === datasetSeqRef.current) setDatasetBusy(false);
    }
  };

  const removeDataset = () => {
    datasetSeqRef.current += 1;
    setDataset(null);
    setDatasetBusy(false);
    touch();
  };

  const patchStep = useCallback(
    (id: string, patch: Partial<StepDraft>) => {
      setSteps((prev) => prev.map((step) => (step.id === id ? { ...step, ...patch } : step)));
      touch();
    },
    [touch],
  );

  const patchStepRequest = useCallback(
    (id: string, next: RequestPayload) => {
      setSteps((prev) => prev.map((step) => (step.id === id ? { ...step, request: next } : step)));
      touch();
    },
    [touch],
  );

  const patchStepOps = useCallback(
    (id: string, ops: PostOp[]) => {
      setSteps((prev) =>
        prev.map((step) => {
          if (step.id !== id) return step;
          // 首次编辑物化的基底用点开时的预览（WHTEST-1981）：emptyRequest() 会让纯引用
          // 步骤变成没有方法 / 路径的空副本，保存后执行直接跳过。
          const base = step.request || previews.get(id)?.request || emptyRequest();
          return { ...step, request: { ...base, post: ops } };
        }),
      );
      touch();
    },
    [touch, previews],
  );

  /** 打开步骤详情：纯引用步骤只取源配置做预览，不写进 steps——首次编辑才物化成副本
   * （WHTEST-1954：点开即物化会让「返回」被误拦、保存后引用语义静默变成副本）。
   * 物化语义取源必须直连（WHTEST-1955）：本地缓存只服务展示，跨页签改源后按缓存
   * 物化会写出过期配置。 */
  const selectStep = useCallback(
    async (id: string) => {
      selectedIdRef.current = id;
      setSelectedId(id);
      setViewer({ kind: 'empty' });
      const step = steps.find((row) => row.id === id);
      if (!step || step.kind === 'wait' || step.request) return; // 只读用户同样预览（WHTEST-2040）
      const sourceId = step.itemId || '';
      if (!sourceId) return;
      try {
        const res = (await read('tests/get', { id: sourceId })) as { item?: StepDraftRequest } | null;
        const item = res?.item ?? null;
        if (item && item.id) caseCacheRef.current.set(sourceId, item);
        if (!item) return;
        const tc = (item.testCase && typeof item.testCase === 'object' ? item.testCase : null) as { code?: unknown } | null;
        setPreviews((prev) => {
          const next = new Map(prev);
          next.set(id, {
            request: normalizePayload({ ...((item.request ?? {}) as Record<string, unknown>) }),
            source: {
              code: str(tc?.code),
              name: str(item.name),
              method: str(item.method),
              path: str(item.path),
            },
          });
          return next;
        });
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [readOnly, steps],
  );

  /* ---------- 步骤增删移 ---------- */

  const moveStep = (idx: number, dir: -1 | 1) => {
    const target = idx + dir;
    if (target < 0 || target >= steps.length) return;
    const next = [...steps];
    const [moved] = next.splice(idx, 1);
    next.splice(target, 0, moved);
    setSteps(next);
    touch();
  };

  const removeStep = (idx: number) => {
    const row = steps[idx];
    setSteps(steps.filter((_, i) => i !== idx));
    if (row && row.id === selectedId) setSelectedId('');
    touch();
  };

  const openApiPicker = useCallback(async () => {
    setApiPickOpen(true);
    try {
      const res = (await read('apis/list', { all: true })) as { items?: unknown; total?: unknown } | null;
      const rows = (Array.isArray(res?.items) ? res.items : []).filter(
        (item): item is ApiRow => Boolean(item) && typeof item === 'object' && str((item as ApiRow).id) !== '',
      );
      setApiRows(rows);
      const total = Number(res?.total) || 0;
      setApiPickCapped(rows.length < total ? total : 0);
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    }
  }, []);

  const addApiStep = async (api: ApiRow) => {
    setApiPickOpen(false);
    const seq = seqRef.current;
    let request = emptyRequest();
    try {
      const res = (await read('apis/get', { id: api.id })) as { item?: Record<string, unknown> } | null;
      if (seq !== seqRef.current) return;
      request = requestFromApiDef(res?.item ?? null);
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    }
    const draft: StepDraft = {
      id: uid('st'),
      kind: 'api',
      enabled: true,
      apiId: api.id,
      name: str(api.name),
      // 新建 api 步骤默认带一条「状态码=200」断言（WHTEST-2124）：与新建用例同口径。
      request: request.post.length ? request : { ...request, post: [defaultAssertionOp()] },
      source: { code: str(api.code), name: str(api.name), method: str(api.method), path: str(api.path) },
    };
    setSteps((prev) => [...prev, draft]);
    setSelectedId(draft.id);
    touch();
  };

  const addWaitStep = () => {
    const draft: StepDraft = { id: uid('wait'), kind: 'wait', enabled: true, ms: 1000, source: null };
    setSteps((prev) => [...prev, draft]);
    setSelectedId(draft.id);
    touch();
  };

  const addCopiedCaseStep = async (caseId: string) => {
    setCasePickOpen(false);
    const seq = seqRef.current;
    try {
      const res = (await read('tests/get', { id: caseId })) as { item?: StepDraftRequest } | null;
      if (seq !== seqRef.current) return;
      const item = res?.item ?? null;
      if (!item) throw codedError('not_found', '');
      caseCacheRef.current.set(caseId, item);
      const tc = (item.testCase && typeof item.testCase === 'object' ? item.testCase : null) as { code?: unknown } | null;
      const draft: StepDraft = {
        id: uid('st'),
        kind: 'case',
        enabled: true,
        itemId: caseId,
        name: str(item.name),
        request: normalizePayload({ ...((item.request ?? {}) as Record<string, unknown>) }),
        source: { code: str(tc?.code), name: str(item.name), method: str(item.method), path: str(item.path) },
      };
      setSteps((prev) => [...prev, draft]);
      setSelectedId(draft.id);
      touch();
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    }
  };

  /* ---------- 同步（按参数名回源） ---------- */

  const syncStep = useCallback(
    async (step: StepDraft) => {
      const sourceId = step.itemId || step.apiId || '';
      if (!sourceId || step.kind === 'wait') return;
      const seq = seqRef.current;
      try {
        if (step.kind === 'api') {
          const res = (await read('apis/get', { id: sourceId })) as { item?: Record<string, unknown> } | null;
          if (seq !== seqRef.current) return;
          const item = res?.item ?? null;
          if (!item) throw codedError('not_found', '');
          const source = requestFromApiDef(item);
          patchStep(step.id, {
            request: syncStepRequest(step.request || emptyRequest(), source),
            name: str(item.name),
            source: { code: str(item.code), name: str(item.name), method: str(item.method), path: str(item.path) },
          });
        } else {
          // 同步必须直取源（WHTEST-1928）：本地缓存只服务展示，跨页签改源后按缓存合并
          // 会把过期配置静默写进步骤。
          const res = (await read('tests/get', { id: sourceId })) as { item?: StepDraftRequest } | null;
          if (seq !== seqRef.current) return;
          const item = (res?.item ?? null) as StepDraftRequest | null;
          if (item && item.id) caseCacheRef.current.set(sourceId, item);
          if (!item) throw codedError('not_found', '');
          const tc = (item.testCase && typeof item.testCase === 'object' ? item.testCase : null) as { code?: unknown } | null;
          const source = normalizePayload({ ...((item.request ?? {}) as Record<string, unknown>) });
          patchStep(step.id, {
            request: syncStepRequest(step.request || source, source),
            name: str(item.name),
            source: { code: str(tc?.code), name: str(item.name), method: str(item.method), path: str(item.path) },
          });
        }
        message.success(t.stepSyncDone);
      } catch (err) {
        const msg = resolveError(err);
        if (msg) message.error(msg);
      }
    },
    [patchStep, t],
  );

  /* ---------- 步骤调试发送 ---------- */

  const sendStep = useCallback(
    async (step: StepDraft) => {
      if (sending.current) return;
      // 纯引用步骤用点开时的预览发送（未物化也能调试；首次编辑才落副本，WHTEST-1954）。
      const draft = step.request || previews.get(step.id)?.request;
      if (!draft) return;
      const requestPayload = collectRequest(draft);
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
      const assertionRows = assertionsOfOps(requestPayload.post);
      const extractRows = extractsOfOps(requestPayload.post);
      sending.current = true;
      sendStepIdRef.current = step.id;
      const sendTargetId = step.id;
      setViewer({ kind: 'pending' });
      try {
        const env = envs.selectedEnv;
        const nodeId = envs.selectedNodeId;
        const res = (await projectWrite('debug/send', {
          ...(env ? { environmentId: env.id } : { noEnvironment: true }),
          ...(nodeId ? { nodeId } : {}),
          request: requestPayload,
          ...(assertionRows.length ? { assertions: assertionRows } : {}),
          ...(extractRows.length ? { extracts: extractRows } : {}),
        })) as SendResult | null;
        // 已切到别的步骤：响应不再串显（WHTEST-2039）。
        if (sendStepIdRef.current !== sendTargetId || selectedIdRef.current !== sendTargetId) return;
        setViewer({ kind: 'result', result: (res && typeof res === 'object' ? res : {}) as SendResult });
      } catch (err) {
        if (sendStepIdRef.current !== sendTargetId || selectedIdRef.current !== sendTargetId) return;
        setViewer({ kind: 'error', message: resolveError(err) });
      } finally {
        sending.current = false;
      }
    },
    [envs.selectedEnv, envs.selectedNodeId, previews, t],
  );

  /* ---------- 保存 ---------- */

  const onFinish = async (values: ScenarioFormValues) => {
    if (saving || readOnly) return;
    const caseSteps = steps.filter((step) => step.kind !== 'wait');
    if (!caseSteps.length) {
      message.error(t.needStep);
      return;
    }
    const stepPayload = steps.map((step) => {
      if (step.kind === 'wait') {
        const wait: Record<string, unknown> = {
          id: step.id,
          type: 'wait',
          enabled: step.enabled,
          ms: Math.min(Math.max(Math.floor(Number(step.ms) || 1), 1), 60000),
        };
        if (step.name) wait.name = step.name; // wait 步骤名随保存保留（WHTEST-2004）
        return wait;
      }
      const base: Record<string, unknown> = { id: step.id, type: step.kind, enabled: step.enabled };
      if (step.kind === 'case' && step.itemId) base.itemId = step.itemId;
      if (step.kind === 'api' && step.apiId) base.apiId = step.apiId;
      if (step.name) base.name = step.name;
      if (step.request) {
        const collected = collectRequest(step.request);
        base.request = collected;
        base.assertions = assertionsOfOps(collected.post);
        base.extracts = extractsOfOps(collected.post);
      }
      return base;
    });
    setSaving(true);
    try {
      const payload: Record<string, unknown> = {
        name: values.name.trim(),
        description: values.description,
        steps: stepPayload,
        itemIds: steps.filter((step) => step.kind === 'case' && step.itemId).map((step) => step.itemId as string),
        failureStrategy: values.stopOnFail ? 'stop' : 'continue',
        dataset: dataset
          ? { filename: dataset.filename, columns: dataset.columns, rows: dataset.rows }
          : null,
      };
      if (testCase) payload.testCase = testCase;
      await write(scenarioId ? 'scenarios/update' : 'scenarios/create', scenarioId ? { id: scenarioId, ...payload } : payload);
      message.success(t.saved);
      afterWrite();
      reload();
      onClose();
    } catch (err) {
      const msg = resolveError(err);
      if (msg) message.error(msg);
    } finally {
      setSaving(false);
    }
  };

  const onFinishFailed: NonNullable<FormProps<ScenarioFormValues>['onFinishFailed']> = ({ errorFields }) => {
    const text = errorFields[0]?.errors?.[0];
    if (text) message.error(text);
  };

  const back = async () => {
    if (dirty && !readOnly) {
      const ok = await confirmAsk({
        title: t.discardChangesTitle,
        message: t.discardChangesMsg,
        confirmLabel: t.discardAction,
        cancelLabel: t.cancel,
      });
      if (!ok) return;
    }
    onClose();
  };

  /* ---------- 用例挑选列表 ---------- */

  const loadCaseRows = useCallback(
    async (keyword: string) => {
      // 挑选列表用独立序列（WHTEST-1949）：共用 seqRef 会在装载期间打开挑选器时抢占
      // 装载的 seq，装载结果被静默丢弃、loading 永远不落。
      const seq = ++caseSeqRef.current;
      setCaseLoading(true);
      try {
        const res = (await read('tests/list', { all: true, ...(keyword ? { keyword } : {}) })) as { items?: unknown; modules?: unknown; total?: unknown } | null;
        if (seq !== caseSeqRef.current) return;
        const rows = (Array.isArray(res?.items) ? res.items : []).filter(
          (item): item is PickCaseRow => Boolean(item) && typeof item === 'object' && str(item && (item as PickCaseRow).id) !== '',
        );
        setCaseRows(rows);
        setCaseModules(normalizeModules(res?.modules));
        const total = Number(res?.total) || 0;
        setCasePickCapped(rows.length < total ? total : 0);
      } catch (err) {
        if (seq !== caseSeqRef.current) return;
        const msg = resolveError(err);
        if (msg) message.error(msg);
      } finally {
        if (seq === caseSeqRef.current) setCaseLoading(false);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );

  const onCaseSearch = (value: string) => {
    setCaseSearch(value);
    if (searchTimerRef.current !== null) window.clearTimeout(searchTimerRef.current);
    searchTimerRef.current = window.setTimeout(() => {
      searchTimerRef.current = null;
      setCaseKeyword(value.trim());
      void loadCaseRows(value.trim());
    }, SEARCH_DEBOUNCE_MS);
  };

  /* ---------- 用例挑选树（WHTEST-2357：目录 → 接口 → 用例，与套件挑选同一套展示） ---------- */

  const caseTree = useMemo(
    () => buildCasePickTree(caseRows, caseModules, '', host.lang, casePickCapped),
    [caseRows, caseModules, casePickCapped, host.lang],
  );
  const caseExpandedKeys: React.Key[] = caseKeyword
    ? caseTree.allExpandableKeys
    : caseTree.allExpandableKeys.filter((key) => caseDirExpanded.has(String(key).slice(2)));

  const onCaseTreeExpand = (keys: React.Key[], info: { expanded: boolean; node: { key: React.Key } }): void => {
    const path = String(info.node.key).slice(2);
    setCaseDirExpanded((prev) => {
      const next = new Set(prev);
      if (info.expanded) next.add(path);
      else next.delete(path);
      return next;
    });
  };

  // 点目录 / 接口行交给展开；点用例行即添加为步骤（沿用原平铺列表的单击语义）。
  const onCaseTreeSelect = (_keys: React.Key[], info: { node: { key: React.Key } }): void => {
    const k = String(info.node.key);
    if (!k.startsWith('c:')) return;
    void addCopiedCaseStep(k.slice(2));
  };

  /* ---------- 渲染 ---------- */

  const env = envs.selectedEnv;
  const urlPrefix = str(env?.baseUrl);
  const pathPlaceholder = env ? t.pathPlaceholderEnv : t.pathPlaceholderFull;
  const statusLabel = (status: string) => (t.caseStatusLabels as Record<string, string>)[status] || status || '—';

  const renderStepRow = (step: StepDraft, idx: number) => {
    const off = step.enabled === false;
    return (
      <div
        key={step.id}
        className={`at-step-row at-scn-step${off ? ' is-off' : ''}${step.id === selectedId ? ' is-selected' : ''}`}
        role="button"
        tabIndex={0}
        data-step-id={step.id}
        onClick={() => void selectStep(step.id)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            void selectStep(step.id);
          }
        }}
      >
        <span className="at-step-toggle" onClick={(e) => e.stopPropagation()}>
          <Checkbox
            checked={step.enabled !== false}
            aria-label={`${t.toggleEnabledTitle} · ${step.kind === 'wait' ? t.stepWait : step.source?.name || step.name || step.id}`}
            title={t.toggleEnabledTitle}
            disabled={readOnly}
            onClick={(e) => e.stopPropagation()}
            onChange={(e) => patchStep(step.id, { enabled: e.target.checked })}
          />
        </span>
        <span className="at-step-no" aria-hidden="true">
          {idx + 1}
        </span>
        <div className="at-step-main">
          {step.kind === 'wait' ? (
            <div className="at-step-title">
              <span className="at-step-wait">
                <AppIcon icon={Clock} size={14} />
                <span>{t.stepWait}</span>
              </span>
            </div>
          ) : (
            <div className="at-step-title">
              {step.kind === 'api' ? <span className="at-op-type">{t.stepTypeApi}</span> : null}
              {step.source?.code ? <span className="at-code">{step.source.code}</span> : null}
              <span className="at-ellipsis">{step.source?.name || step.name || step.id}</span>
              {!step.request && step.kind === 'case' ? <span className="at-tag">{t.stepFollowSource}</span> : null}
            </div>
          )}
          {step.kind !== 'wait' ? (
            <div className="at-step-sub">
              {step.missing ? (
                <span className="at-step-missing">{t.stepDeleted}</span>
              ) : step.source && (step.source.method || step.source.path) ? (
                <span className="at-api" title={`${step.source.code} ${step.source.name}`}>
                  <MethodBadge method={step.source.method} />
                  <span className="at-mono at-ellipsis">{step.source.path || '—'}</span>
                </span>
              ) : (
                <span className="at-muted">{t.unconfigured}</span>
              )}
            </div>
          ) : null}
        </div>
        <div className="at-step-actions">
          <Button
            variant="text"
            color="default"
            data-act="up"
            icon={<AppIcon icon={ArrowUp} size={14} />}
            title={t.actionMoveUp}
            aria-label={t.actionMoveUp}
            disabled={idx === 0}
            onClick={(e) => {
              e.stopPropagation();
              moveStep(idx, -1);
            }}
          />
          <Button
            variant="text"
            color="default"
            data-act="down"
            icon={<AppIcon icon={ArrowDown} size={14} />}
            title={t.actionMoveDown}
            aria-label={t.actionMoveDown}
            disabled={idx === steps.length - 1}
            onClick={(e) => {
              e.stopPropagation();
              moveStep(idx, 1);
            }}
          />
          <Button
            variant="text"
            color="danger"
            data-act="remove"
            icon={<AppIcon icon={X} size={14} />}
            title={t.actionRemove}
            aria-label={t.actionRemove}
            disabled={readOnly}
            onClick={(e) => {
              e.stopPropagation();
              removeStep(idx);
            }}
          />
        </div>
      </div>
    );
  };

  const detailNode = (() => {
    if (!selectedView) {
      return (
        <div className="at-scn-detail">
          <div className="at-scn-detail-head">
            <h3 className="at-section-title">{t.scnDetailTitle}</h3>
          </div>
          <div className="at-scn-detail-empty">
            <EmptyData variant="plain" module="default" title={t.scnNoStepSelected} description={t.scnNoStepSelectedDesc} />
          </div>
        </div>
      );
    }
    if (selectedView.kind === 'wait') {
      return (
        <div className="at-scn-detail">
          <div className="at-field">
            <label className="at-label" htmlFor="at-scn-wait-ms">
              {t.colHookMs}
            </label>
            <Input
              id="at-scn-wait-ms"
              className="at-num"
              type="number"
              min={1}
              max={60000}
              step={500}
              style={{ maxWidth: 220 }}
              value={String(Math.floor(Number(selectedView.ms)) || '')}
              placeholder="1000"
              disabled={readOnly || selectedView.enabled === false}
              onChange={(e) => patchStep(selectedView.id, { ms: Math.floor(Number(e.target.value)) })}
            />
            <p className="at-hint">{t.stepWaitHint}</p>
          </div>
        </div>
      );
    }
    const source = selectedView.source;
    const sendBtn = (
      <Button
        type="primary"
        className="at-url-send"
        icon={<AppIcon icon={Send} size={14} />}
        disabled={sending.current || !selectedView.request}
        onClick={() => void sendStep(selectedView)}
      >
        {sending.current ? t.sending : t.send}
      </Button>
    );
    return (
      <div className="at-scn-detail">
        <div className="at-scn-detail-head">
          <span className="at-op-type">{selectedView.kind === 'api' ? t.stepTypeApi : t.stepTypeCase}</span>
          {source?.code ? <span className="at-code">{source.code}</span> : null}
          <span className="at-ellipsis at-scn-detail-name" title={source?.name}>
            {source?.name || selectedView.name || selectedView.id}
          </span>
          {!selectedView.request ? <span className="at-tag">{t.stepFollowSource}</span> : null}
          <span className="at-spacer" aria-hidden="true" />
          <Button
            icon={<AppIcon icon={RefreshCcw} size={14} />}
            title={t.stepSyncTitle}
            aria-label={t.stepSyncTitle}
            disabled={readOnly || selectedView.missing}
            onClick={() => void syncStep(selectedView)}
          >
            {t.stepSyncTitle}
          </Button>
        </div>
        {selectedView.request ? (
          <>
            <RequestEditor
              ref={editorRef}
              value={selectedView.request}
              onChange={(next) => patchStepRequest(selectedView.id, next)}
              postOps={selectedView.request.post}
              onPostOpsChange={(ops) => patchStepOps(selectedView.id, ops)}
              urlPrefix={urlPrefix}
              pathPlaceholder={pathPlaceholder}
              urlActions={sendBtn}
            />
            <div className="at-scn-viewer">
              <ResponseViewer state={viewer} lang={host.lang} />
            </div>
          </>
        ) : (
          <p className="at-hint">{t.stepFollowSourceHint}</p>
        )}
      </div>
    );
  })();

  const tc = testCase;
  const addStepMenu: MenuProps = {
    items: [
      { key: 'api', icon: <AppIcon icon={FileCode2} size={14} />, label: t.addApiStep },
      { key: 'case', icon: <AppIcon icon={FileText} size={14} />, label: t.addCaseStep },
      { key: 'wait', icon: <AppIcon icon={Clock} size={14} />, label: t.actionAddWait },
    ],
    onClick: ({ key }) => {
      if (key === 'api') void openApiPicker();
      else if (key === 'case') {
        setCasePickOpen(true);
        if (!caseRows.length) void loadCaseRows('');
      } else if (key === 'wait') addWaitStep();
    },
  };

  return (
    <section className="at-scn-editor" aria-label={t.tabScenarios}>
      {confirmDialog}
      <AppForm
        form={form}
        component={false}
        onFinish={(values) => void onFinish(values)}
        onFinishFailed={onFinishFailed}
        onValuesChange={() => setDirty(true)}
      >
      <div className="at-scn-head">
        <Button
          variant="text"
          color="default"
          className="at-scn-back"
          icon={<AppIcon icon={ArrowLeft} size={16} />}
          aria-label={t.back}
          title={t.back}
          onClick={() => void back()}
        >
          {t.back}
        </Button>
        <AppFormItem name="name" noStyle rules={[{ required: true, message: t.nameRequired }]}>
          <Input
            className="at-scn-name"
            maxLength={200}
            autoComplete="off"
            aria-label={t.colName}
            placeholder={t.colName}
            disabled={readOnly || Boolean(tc)}
          />
        </AppFormItem>
        {tc ? (
          <span className={caseRefClass(tc, 'at-scn-case')}>
            <span className="at-code">{strOf(tc.code)}</span>
            <Pill kind={strOf(tc.status)} label={statusLabel(strOf(tc.status))} />
            <CaseChangeMark change={caseChangeOf(tc)} noun={t.nounScenario} />
          </span>
        ) : null}
        <span className="at-scn-field">
          {/* 失败即停（与 UI 自动化套件同款复选框；勾选 = 任一步骤失败后停止后续步骤执行）。 */}
          <AppFormItem name="stopOnFail" valuePropName="checked" noStyle>
            <Checkbox disabled={readOnly} aria-label={t.scenarioStopOnFail}>{t.scenarioStopOnFail}</Checkbox>
          </AppFormItem>
        </span>
        <span className="at-spacer" aria-hidden="true" />
        <Button type="primary" disabled={saving || readOnly} loading={saving} onClick={() => form.submit()}>
          {t.save}
        </Button>
      </div>
      <div className="at-scn-basics">
        <label className="at-label" htmlFor="at-scn-desc">
          {t.colDescription}
        </label>
        <AppFormItem name="description" noStyle>
          <Input.TextArea
            id="at-scn-desc"
            rows={2}
            maxLength={2000}
            disabled={readOnly}
          />
        </AppFormItem>
        <div className="at-scn-dataset">
          <span className="at-scn-dataset-label">{t.datasetLabel}</span>
          {dataset ? (
            <span className="at-scn-dataset-file">
              <AppIcon icon={FileSpreadsheet} size={14} />
              <span className="at-scn-dataset-name at-ellipsis" title={dataset.filename}>
                {dataset.filename}
              </span>
              <span className="at-muted">{t.datasetSummary(dataset.rows.length, dataset.columns.length)}</span>
              <AppUpload
                showUploadList={false}
                multiple={false}
                accept=".csv,text/csv"
                disabled={readOnly || datasetBusy}
                beforeUpload={(chosen) => {
                  void uploadDataset(chosen as unknown as File);
                  return false;
                }}
              >
                <Button variant="text" color="default" disabled={readOnly || datasetBusy} loading={datasetBusy}>
                  {t.datasetReplace}
                </Button>
              </AppUpload>
              <Button
                variant="text"
                color="danger"
                disabled={readOnly || datasetBusy}
                onClick={removeDataset}
              >
                {t.actionRemove}
              </Button>
            </span>
          ) : (
            <AppUpload
              showUploadList={false}
              multiple={false}
              accept=".csv,text/csv"
              disabled={readOnly || datasetBusy}
              beforeUpload={(chosen) => {
                void uploadDataset(chosen as unknown as File);
                return false;
              }}
            >
              <Button
                icon={<AppIcon icon={Upload} size={14} />}
                disabled={readOnly || datasetBusy}
                loading={datasetBusy}
              >
                {t.datasetUpload}
              </Button>
            </AppUpload>
          )}
          <span className="at-hint at-scn-dataset-hint">{t.datasetHint}</span>
          {dataset ? (
            <span className="at-hint at-scn-dataset-cols" title={dataset.columns.join(', ')}>
              {t.datasetColumns(dataset.columns.join(', '))}
            </span>
          ) : null}
        </div>
      </div>
      </AppForm>
      <div className="at-scn-split">
        <div className="at-scn-steps" role="list" aria-label={t.scenarioSteps}>
          <div className="at-scn-steps-head">
            <h3 className="at-section-title">
              <span>{t.scenarioSteps}</span>
              {steps.length ? <span className="at-count">{steps.length}</span> : null}
            </h3>
            <span className="at-spacer" />
            {!readOnly ? (
              <Dropdown trigger={['click']} menu={addStepMenu} disabled={readOnly}>
                <Button icon={<AppIcon icon={Plus} size={14} />} disabled={readOnly}>
                  {t.actionAddStep}
                </Button>
              </Dropdown>
            ) : null}
          </div>
          {loading ? (
            <div className="at-inline-loading" role="status">
              <Spin />
              <span>{t.loading}</span>
            </div>
          ) : steps.length ? (
            steps.map((step, idx) => renderStepRow(step, idx))
          ) : (
            <EmptyData variant="plain" module="default" title={t.noSteps} description={t.noStepsDesc} />
          )}
        </div>
        <div className="at-scn-right">{detailNode}</div>
      </div>
      <PickApiDialog
        open={apiPickOpen}
        apis={apiRows}
        cappedTotal={apiPickCapped}
        onClose={() => setApiPickOpen(false)}
        onPick={(apiId) => {
          const row = apiRows.find((item) => item.id === apiId);
          if (row) void addApiStep(row);
        }}
      />
      <AppDialog
        open={casePickOpen}
        onClose={() => setCasePickOpen(false)}
        title={t.addCaseStep}
        size="md"
        footer={
          <div className="at-dlg-foot">
            <Button onClick={() => setCasePickOpen(false)}>{t.close}</Button>
          </div>
        }
      >
        <div className="at-stack">
          <AppSearch
            block
            value={caseSearch}
            placeholder={t.searchTestsPicker}
            aria-label={t.searchTestsPicker}
            onChange={(e) => onCaseSearch(e.target.value)}
          />
          <div className="at-pick-list at-pick-list--tall">
            {caseLoading ? (
              <div className="at-inline-loading" role="status">
                <Spin />
                <span>{t.loading}</span>
              </div>
            ) : caseRows.length ? (
              <PickTree
                className="app-tree at-pick-tree"
                nodes={caseTree.nodes}
                meta={caseTree.meta}
                t={t}
                countTitle={t.runPickTests}
                selectedKeys={[]}
                expandedKeys={caseExpandedKeys}
                onExpand={onCaseTreeExpand}
                onSelect={onCaseTreeSelect}
                aria-label={t.addCaseStep}
              />
            ) : (
              <EmptyData variant="plain" module="default" title={t.noMoreTests} />
            )}
          </div>
        </div>
      </AppDialog>
    </section>
  );
}
