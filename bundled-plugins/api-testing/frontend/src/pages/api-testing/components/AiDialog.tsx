/**
 * AI 生成弹窗，ported from the vanilla `ui/ai.js`: server-driven generation jobs (manifest
 * `aiJobs.driver = server`). 开始生成 creates the server job directly (`ai/job-create` with
 * `driver: "server"`): the control-plane runner drives one independent model turn per batch, each
 * recorded as its own system AI chat session, so results survive leaving the page without routing
 * through a host user conversation. 首个系统会话一开跑，过程就交给宿主的 AI 对话面板（弹出并
 * 聚焦这条会话），弹窗随即自动关闭、后台盯着任务落定；面板打不开（没有对话权限 / 旧宿主 /
 * 正在完整对话页）时弹窗自己当监视器。Reopening adopts the in-flight / unsettled job of the
 * current owner + version, and cancel / resume / retry / discard keep working as before.
 *
 * Steps: select → running → paused (interrupted | settleStuck) → result. A cancelled job never
 * reaches the result page: once the runner settles it, the dialog discards the job and returns to
 * select (取消即终局，不必再点一次「重新开始」). `viewSeq` guards every
 * async hop against a closed / re-opened view (跨视图串台); in-flight discards are tracked so a
 * reopen waits for them before re-reading the job; a settled job that never lands its save for
 * 120s parks as `settleStuck`; 3 consecutive poll errors fail back to select.
 *
 * Two modes: `mode="apis"` generates API cases from picked APIs; `mode="cases"` generates one
 * scenario case per picked test case (provider = the test-cases plugin's read exports).
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { App as AntdApp, Alert, Button, Select, Space, Spin, Typography } from 'antd';
import { PlayCircleOutlined, ReloadOutlined } from '@ant-design/icons';
import { X } from 'lucide-react';
import type { DataNode } from 'antd/es/tree';
import { useHost } from '../../../hooks/useHost';
import { useEnvs } from '../../../hooks/useEnvs';
import { usePluginModalMask } from '../../../hooks/usePluginModalMask';
import { getCopy } from '../../../i18n';
import {
  casesExportsAvailable,
  getBridge,
  openChatSession,
  pluginCasesCall,
  prepare,
  resolveError,
  uploadFormFile,
} from '../../../api';
import { SEARCH_DEBOUNCE_MS } from '../../../constants';
import { AppDialog } from '../../../components/AppDialog';
import { AppUpload } from '../../../components/upload';
import { AppSearch } from '../../../components/search';
import { AppTree } from '../../../components/tree';
import { EmptyData } from '../../../components/empty';
import { useConfirmAction } from '../../../components/ConfirmDialog';
import { AppIcon } from '../../../components/icon/AppIcon';
import { CasePickerModal, type PickedCase } from './casepicker/CasePickerModal';
import {
  normalizeItems,
  normalizeModules,
  type ApiRow,
} from './apiTreeModel';
import { buildApiPickTree } from './picktree/pickTreeModel';
import { strOf } from './casepicker/caseGroups';

const CASE_GET_EXPORT = 'cases.get@1';
// A settled job that stays unapplied this long is not a live save any more: stop the poll and
// let the user retry saving / cancel instead of spinning forever.
const SETTLE_WAIT_MS = 120000;
const POLL_VISIBLE_MS = 2000;
const POLL_HIDDEN_MS = 10000;
const POLL_ERROR_LIMIT = 3;
/** 结果页 rejected 列表展示上限（总数取 progress.rejectedCount）。 */
const REJECTED_SHOWN = 10;
/** 系统会话在批次开跑时才建（通常建任务后几百毫秒内）：出现之前对话面板开不出来，这段时间加密轮询。 */
const CHAT_WAIT_POLL_MS = 300;
/** 加密等待的上限：任务迟迟没有产出会话（排队 / 冷却）时就不再等，弹窗继续当监视器。 */
const CHAT_WAIT_MAX_MS = 10000;

const AI_FILE_COPY: Record<
  'zh' | 'en',
  { label: string; hint: string; choose: string; uploading: string; uploaded: (name: string) => string }
> = {
  zh: {
    label: '测试文件（可选）',
    hint: '为文件上传类接口提前上传真实文档；生成时引用项目文件库里的文件，缺失时会自动生成并持久化示例文档。',
    choose: '上传文件',
    uploading: '上传中…',
    uploaded: (name) => `已上传 ${name}`,
  },
  en: {
    label: 'Test files (optional)',
    hint: 'Pre-upload real documents for file-upload APIs. Generation references project files, and creates + persists a sample document when none exists.',
    choose: 'Upload file',
    uploading: 'Uploading…',
    uploaded: (name) => `Uploaded ${name}`,
  },
};

type AiStep = 'select' | 'running' | 'paused' | 'result';
type DialogMode = 'apis' | 'cases';
type NavigateTarget = 'apis' | 'scenarios';

export interface AiDialogProps {
  open: boolean;
  /** apis = 按所选接口生成接口用例；cases = 按所选测试用例生成场景用例（每条一个场景）。 */
  mode: DialogMode;
  onClose: () => void;
  /** 结果页落地（轮询观察到任务保存完成）后的刷新回调：页面绑 afterWrite + 本页重取。 */
  onDone?: () => void;
  /** 结果页「查看」按钮：弹窗已先关闭，再切到目标页签。 */
  onNavigate?: (target: NavigateTarget) => void;
  /** 发起即离场（统一其他插件口径）后，宿主 AI 对话面板打不开时请宿主把监视弹窗带回来。 */
  onHandoffFailed?: () => void;
}

interface AiJobProgress {
  batchCount?: unknown;
  doneBatches?: unknown;
  pendingBatches?: unknown;
  interruptedBatches?: unknown;
  failedBatches?: unknown;
  scenarioCount?: unknown;
  testItemCount?: unknown;
  reusedCount?: unknown;
  rejectedCount?: unknown;
}

interface AiJobView {
  id?: unknown;
  mode?: unknown;
  status?: unknown;
  createdAt?: unknown;
  applied?: unknown;
  applyError?: unknown;
  truncated?: unknown;
  summary?: unknown;
  progress?: unknown;
  rejected?: unknown;
  /** 任务 runner 还在驱动时才带的系统对话会话 [{ batchIndex, sessionId }]（按批次序）。 */
  chatSessions?: unknown;
}

/** 任务第一条系统对话会话（批次序）；没有、或条目残缺时为空串。 */
function firstChatSessionId(job: AiJobView | null): string {
  if (!job || !Array.isArray(job.chatSessions)) return '';
  const first = job.chatSessions.find(
    (item) =>
      Boolean(item) &&
      typeof item === 'object' &&
      typeof (item as { sessionId?: unknown }).sessionId === 'string' &&
      Boolean((item as { sessionId: string }).sessionId.trim()),
  ) as { sessionId?: unknown } | undefined;
  return typeof first?.sessionId === 'string' ? first.sessionId.trim() : '';
}

interface AiCaseSnapshot {
  id: string;
  code: string;
  title: string;
  module: string;
  priority: string;
  status: string;
  preconditions: string;
  steps: { action: string; expected: string }[];
  versionId: string;
}

/** Single mutable state object mirroring the vanilla `S`; renders re-read it after `bump()`. */
interface AiState {
  open: boolean;
  step: AiStep;
  /** 打开弹窗时捕获的项目 / 版本：close 事件晚于范围切换，随关闭发出的丢弃按任务自己的版本走。 */
  projectId: string;
  versionId: string;
  /**
   * 执行环境选择：null = 还没动过（跟随页面当前环境，异步到达也能补上默认值）；
   * '' = 用户明确清空（自测按宿主回退执行，环境不通如实标未验证）；否则是选中的环境 id。
   */
  envId: string | null;
  providerAvailable: boolean;
  cases: AiCaseSnapshot[];
  apiPicked: Set<string>;
  apiItems: ApiRow[];
  apiModules: string[];
  apiTotal: number;
  apiKeyword: string;
  apiKeywordInput: string;
  apiLoading: boolean;
  apiLoaded: boolean;
  apiError: unknown;
  apiSeq: number;
  /** 用户显式展开的目录路径：目录默认全收起，展开只记录例外（与接口页主树同口径）。 */
  apiExpandedDirs: Set<string>;
  job: AiJobView | null;
  starting: boolean;
  cancelling: boolean;
  startedAt: number;
  pollErrors: number;
  viewSeq: number;
  settledAt: number;
  settleStuck: boolean;
  error: unknown;
}

function initialState(): AiState {
  return {
    open: false,
    step: 'select',
    projectId: '',
    versionId: '',
    envId: null,
    providerAvailable: false,
    cases: [],
    apiPicked: new Set<string>(),
    apiItems: [],
    apiModules: [],
    apiTotal: 0,
    apiKeyword: '',
    apiKeywordInput: '',
    apiLoading: false,
    apiLoaded: false,
    apiError: null,
    apiSeq: 0,
    apiExpandedDirs: new Set<string>(),
    job: null,
    starting: false,
    cancelling: false,
    startedAt: 0,
    pollErrors: 0,
    viewSeq: 0,
    settledAt: 0,
    settleStuck: false,
    error: null,
  };
}

function asJob(value: unknown): AiJobView | null {
  return value && typeof value === 'object' ? (value as AiJobView) : null;
}

function asRec(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function pnum(progress: AiJobProgress | null, key: keyof AiJobProgress): number {
  return Number(progress?.[key]) || 0;
}

/** 任务视图里已落库的条数（接口用例 + 场景用例）。 */
function jobGeneratedCount(job: AiJobView): number {
  const progress = (job.progress || {}) as AiJobProgress;
  return pnum(progress, 'scenarioCount') + pnum(progress, 'testItemCount');
}

export function AiDialog({ open, mode, onClose, onDone, onNavigate, onHandoffFailed }: AiDialogProps) {
  const host = useHost();
  const envs = useEnvs();
  const { message } = AntdApp.useApp();
  const { dialog: confirmDialog, ask: confirmAsk } = useConfirmAction();
  const t = getCopy(host.lang);
  usePluginModalMask(open);

  const s = useRef<AiState>(initialState());
  const [, setRev] = useState(0);
  const [seedFiles, setSeedFiles] = useState<{ id: string; filename: string }[]>([]);
  const [seedBusy, setSeedBusy] = useState(false);
  const bump = useCallback(() => setRev((n) => n + 1), []);
  const st = s.current;

  const pollTimerRef = useRef<number | null>(null);
  const tickerRef = useRef<number | null>(null);
  /** 在途的丢弃请求：重开取任务前等它们落定，不然会取回刚丢弃的旧结果。 */
  const discardingRef = useRef<Set<Promise<unknown>>>(new Set());
  const debounceRef = useRef<number | null>(null);
  const lastOpenRef = useRef(false);
  const scopeKeyRef = useRef('');
  /** 弹窗是「交给对话面板」后自动关掉的（不是用户关的）：后台的收尾观察接着跑。 */
  const handedOffRef = useRef(false);
  /** 交给对话面板后在后台收尾观察的那次视图（viewSeq）；重开弹窗 / 换范围 / 卸载即停。 */
  const detachedRef = useRef<number | null>(null);
  /** 上次看到的已落库条数（每个任务从建任务 / 收养时的条数记起，见 refreshOnGenerated）。 */
  const generatedRef = useRef(0);
  const pickerSeqRef = useRef(0);
  const [pickerOpen, setPickerOpen] = useState(false);
  /** 虚拟滚动：量树视口高度（量不到时不传 height，退回全量渲染）。 */
  const [apiTreeHeight, setApiTreeHeight] = useState(0);
  const apiTreeRoRef = useRef<ResizeObserver | null>(null);
  const apiTreeHostCb = useCallback((el: HTMLDivElement | null): void => {
    apiTreeRoRef.current?.disconnect();
    apiTreeRoRef.current = null;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const measure = (): void => {
      const next = Math.floor(el.clientHeight);
      if (next > 0) setApiTreeHeight((prev) => (prev === next ? prev : next));
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    apiTreeRoRef.current = ro;
  }, []);

  const hostRef = useRef(host);
  const envsRef = useRef(envs);
  const tRef = useRef(t);
  const closeRef = useRef(onClose);
  const doneRef = useRef(onDone);
  /** 回调经 ref 透传：宿主每次渲染传新内联函数，避免把它的引用写进回调依赖。 */
  const onHandoffFailedRef = useRef<(() => void) | undefined>(undefined);
  hostRef.current = host;
  envsRef.current = envs;
  tRef.current = t;
  closeRef.current = onClose;
  doneRef.current = onDone;
  onHandoffFailedRef.current = onHandoffFailed;

  /* ---------- 请求与守卫 ---------- */

  // ai/* 全部是 POST 形的调用：调用方自带版本（prepare 不注入 scopeParams）。
  const aiCall = useCallback(
    (action: string, payload: Record<string, unknown> = {}): Promise<unknown> =>
      prepare(action, {
        projectVersionId: st.versionId,
        driver: 'server',
        language: hostRef.current.lang,
        ...payload,
      }),
    [st],
  );

  const viewCurrent = useCallback(
    (seq: number): boolean => st.open && seq === st.viewSeq,
    [st],
  );

  /* ---------- 供应商探测 ---------- */

  const probeProvider = useCallback(async (): Promise<boolean> => {
    try {
      const ex = await casesExportsAvailable();
      st.providerAvailable = ex.list && ex.get;
    } catch {
      st.providerAvailable = false;
    }
    return st.providerAvailable;
  }, [st]);

  /* ---------- 接口清单 ---------- */

  // 与接口页主树同一条取数：all 全量（服务端按 2000 上限截断）+ 目录注册表，一次拿全整棵树。
  const loadApis = useCallback(
    async (): Promise<void> => {
      if (!st.versionId) return;
      const seq = ++st.apiSeq;
      st.apiLoading = true;
      st.apiError = null;
      bump();
      try {
        const res = (await getBridge().invoke('apis/list', 'GET', {
          projectVersionId: st.versionId,
          keyword: st.apiKeyword,
          all: true,
        })) as { items?: unknown; modules?: unknown; total?: unknown } | null;
        if (seq !== st.apiSeq) return;
        st.apiItems = normalizeItems(res?.items);
        st.apiModules = normalizeModules(res?.modules);
        st.apiTotal = Number(res?.total) || st.apiItems.length;
        st.apiLoaded = true;
      } catch (err) {
        if (seq !== st.apiSeq) return;
        st.apiError = err;
        st.apiLoaded = true;
      } finally {
        if (seq === st.apiSeq) {
          st.apiLoading = false;
          bump();
        }
      }
    },
    [st, bump],
  );

  const onApiSearchInput = useCallback(
    (value: string): void => {
      st.apiKeywordInput = value;
      bump();
      if (debounceRef.current !== null) window.clearTimeout(debounceRef.current);
      debounceRef.current = window.setTimeout(() => {
        debounceRef.current = null;
        if (!st.open || st.step !== 'select') return;
        st.apiKeyword = value.trim();
        void loadApis();
      }, SEARCH_DEBOUNCE_MS);
    },
    [st, bump, loadApis],
  );

  const toggleApiId = useCallback(
    (id: string, checked: boolean): void => {
      if (checked) {
        st.apiPicked.add(id);
      } else {
        st.apiPicked.delete(id);
      }
      bump();
    },
    [st, bump],
  );

  /* ---------- 用例选择 ---------- */

  // 逐条取详情是逐条的串行往返：期间关弹窗 / 换了版本，取到的旧快照必须整批丢弃。
  const addCases = useCallback(
    async (picked: PickedCase[]): Promise<void> => {
      if (!picked.length || !st.open) return;
      const chosen = picked;
      const seq = st.viewSeq;
      const versionId = st.versionId;
      const current = (): boolean => st.open && seq === st.viewSeq && st.versionId === versionId;
      const details: AiCaseSnapshot[] = [];
      for (const item of chosen) {
        if (!current()) return;
        if (st.cases.some((old) => old.id === item.id)) continue;
        try {
          const res = (await pluginCasesCall(CASE_GET_EXPORT, { id: item.id })) as {
            item?: unknown;
          } | null;
          if (!current()) return;
          const detail = asRec(res?.item);
          if (!detail) continue;
          const steps = Array.isArray(detail.steps) ? (detail.steps as unknown[]) : [];
          details.push({
            ...item,
            preconditions: strOf(detail.preconditions),
            steps: steps.map((step) => {
              const rec = asRec(step);
              return { action: strOf(rec?.action), expected: strOf(rec?.expected) };
            }),
            versionId: strOf(detail.versionId),
          });
        } catch (err) {
          if (!current()) return;
          message.error(resolveError(err));
        }
      }
      if (!current()) return;
      st.cases = [...st.cases, ...details];
      bump();
    },
    [st, bump, message],
  );

  const openCasePicker = useCallback((): void => {
    if (!st.open) return;
    pickerSeqRef.current = st.viewSeq;
    setPickerOpen(true);
  }, [st]);

  const removeCase = useCallback(
    (id: string): void => {
      st.cases = st.cases.filter((item) => item.id !== id);
      bump();
    },
    [st, bump],
  );

  /* ---------- 任务观察 ---------- */

  const stopPolling = useCallback((): void => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const stopTicker = useCallback((): void => {
    if (tickerRef.current !== null) {
      window.clearInterval(tickerRef.current);
      tickerRef.current = null;
    }
  }, []);

  const startTicker = useCallback((): void => {
    stopTicker();
    if (!st.startedAt) st.startedAt = Date.now();
    tickerRef.current = window.setInterval(bump, 1000);
  }, [st, stopTicker, bump]);

  const startPolling = useCallback((): void => {
    stopPolling();
    pollTimerRef.current = window.setInterval(
      () => void poll(),
      document.hidden ? POLL_HIDDEN_MS : POLL_VISIBLE_MS,
    );
    void poll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stopPolling]);

  /** 全成功且已保存的任务：结果页展示过后即可丢弃，下次打开回到选择步（契约 §8.3-4）。 */
  const jobFullySuccessful = useCallback((job: AiJobView | null): boolean => {
    if (!job) return false;
    const progress = (job.progress || {}) as AiJobProgress;
    return (
      job.status === 'done'
      && job.applied === true
      // 旧版任务视图可能带 truncated（结果被裁过）：那样的任务不自动丢弃，留给人看。
      && !job.truncated
      && pnum(progress, 'failedBatches') === 0
    );
  }, []);

  /** 发一次丢弃：请求按视图自己的版本走，只在途期间留在 discarding 里，失败不留标记。 */
  const discardJob = useCallback(
    (jobId: string): void => {
      // 请求只能打到当前项目：换了项目时够不着旧项目的任务，回到那个项目后仍能在结果页丢掉它。
      if (!jobId || st.projectId !== hostRef.current.projectId) return;
      const pending = aiCall('ai/job-discard', { jobId, projectVersionId: st.versionId });
      const set = discardingRef.current;
      set.add(pending);
      // 丢弃是幂等的：失败最多让下次打开再看到一次结果页。
      const settled = (): void => {
        set.delete(pending);
      };
      void pending.then(settled, settled);
    },
    [st, aiCall],
  );

  /** 结果页上展示过的全成功任务随关闭丢弃，下次打开回到选择步；其余任务留着，下次打开接着看。 */
  const discardShown = useCallback((): void => {
    const job = st.step === 'result' && jobFullySuccessful(st.job) ? st.job : null;
    st.open = false;
    if (job) discardJob(strOf(job.id));
  }, [st, jobFullySuccessful, discardJob]);

  /** 取消即终局：丢弃任务并回到选择步，不进结果页（不必再点一次「重新开始」）。 */
  const abandonCancelled = useCallback(
    (jobId: string, refresh: boolean): void => {
      stopPolling();
      stopTicker();
      discardJob(jobId);
      st.job = null;
      st.step = 'select';
      st.settledAt = 0;
      st.settleStuck = false;
      st.pollErrors = 0;
      // 取消前已落库的批次要反映到页面树 / 场景列表上。
      if (refresh) doneRef.current?.();
      bump();
    },
    [st, stopPolling, stopTicker, discardJob, bump],
  );

  const settleStep = useCallback((job: AiJobView | null): AiStep => {
    if (!job) return 'select';
    if (job.status === 'running') return 'running';
    if (job.status === 'interrupted') return 'paused';
    return 'result';
  }, []);

  /** 落定任务的整份视图（summary 不带 rejected 列表与收尾说明）。 */
  const fetchFull = useCallback(
    async (seq: number): Promise<AiJobView | null> => {
      const res = (await aiCall('ai/job-get', { summary: false })) as { job?: unknown } | null;
      if (!viewCurrent(seq)) return null;
      const job = asJob(res?.job);
      if (job) st.job = job;
      return st.job;
    },
    [aiCall, viewCurrent, st],
  );

  const fail = useCallback(
    (err: unknown): void => {
      stopPolling();
      stopTicker();
      st.step = 'select';
      st.error = err;
      bump();
    },
    [st, stopPolling, stopTicker, bump],
  );

  /** 打开 / 恢复：读当前版本的进行中或未收尾任务并接着观察。 */
  const loadJob = useCallback(async (): Promise<void> => {
    const seq = ++st.viewSeq;
    try {
      // 上次关闭时的丢弃可能还在途：等它落定再取，不然会取回刚丢弃的旧结果再渲染一次。
      if (discardingRef.current.size) await Promise.allSettled([...discardingRef.current]);
      const res = (await aiCall('ai/job-get', { summary: true })) as { job?: unknown } | null;
      if (!viewCurrent(seq)) return;
      const job = asJob(res?.job);
      if (!job) return;
      st.job = job;
      // 收养在途任务：已落库的条数算既有，不当作新增触发刷新。
      generatedRef.current = jobGeneratedCount(job);
      if (job.status === 'running') {
        st.step = 'running';
        st.startedAt = Date.parse(strOf(job.createdAt)) || Date.now();
        startTicker();
        startPolling();
      } else {
        const next = settleStep(job);
        if (next === 'result' && !job.applied && !job.applyError) {
          // The runner is still applying a settled job: observe until it lands.
          st.step = 'running';
          startPolling();
        } else if (next === 'result') {
          if (job.status === 'cancelled') {
            // 上次取消的任务重开不进结果页：丢弃后直接回到选择步。
            abandonCancelled(strOf(job.id), Boolean(job.applied || job.applyError));
            return;
          }
          // The summary view has no lists; the result step needs the rejected rows and notes.
          const full = await fetchFull(seq);
          if (!full) return;
          st.step = 'result';
        } else {
          st.step = next;
        }
      }
      bump();
    } catch {
      // 恢复失败不打扰：打开时仍可重新生成。
    }
  }, [st, aiCall, viewCurrent, startTicker, startPolling, settleStep, fetchFull, abandonCancelled, bump]);

  /** 已落库条数比上次看到的多就刷新页面：写工具落库的即时刷新走宿主实时通道
   *  （plugin_data_changed → host.dataChanged），这里是它没接上（断线重连的空档 / 没有实时通道）
   *  时的兜底，最多晚一个轮询间隔。 */
  const refreshOnGenerated = useCallback((job: AiJobView) => {
    const generated = jobGeneratedCount(job);
    if (generated <= generatedRef.current) return;
    generatedRef.current = generated;
    doneRef.current?.();
  }, []);

  const poll = useCallback(async (): Promise<void> => {
    if (!st.open || st.step !== 'running' || !st.job) return;
    const seq = st.viewSeq;
    try {
      const res = (await aiCall('ai/job-get', { summary: true })) as { job?: unknown } | null;
      if (!viewCurrent(seq) || st.step !== 'running') return;
      const job = asJob(res?.job);
      if (!job) {
        fail(tRef.current.aiJobMissing);
        return;
      }
      st.pollErrors = 0;
      st.job = job;
      if (job.status === 'running') {
        st.settledAt = 0;
        refreshOnGenerated(job);
        bump();
        return;
      }
      const cancelled = job.status === 'cancelled';
      if (job.status === 'interrupted') {
        stopPolling();
        stopTicker();
        st.step = 'paused';
        bump();
        return;
      }
      if (!job.applied && !job.applyError) {
        st.settledAt = st.settledAt || Date.now();
        if (Date.now() - st.settledAt > SETTLE_WAIT_MS) {
          // The runner is not saving this settled job: stop the hot poll and offer retry / cancel.
          stopPolling();
          stopTicker();
          if (cancelled) {
            // 已取消的任务落不了库：丢弃后回选择步，不摆「收尾卡住」。
            abandonCancelled(strOf(job.id), false);
            return;
          }
          st.step = 'paused';
          st.settleStuck = true;
          bump();
          return;
        }
        bump();
        return;
      }
      if (cancelled) {
        // 取消即终局：runner 落完已存批次后直接回选择步并丢弃，不进结果页。
        abandonCancelled(strOf(job.id), Boolean(job.applied || job.applyError));
        return;
      }
      stopPolling();
      stopTicker();
      // 任务已落定，轮询已停：整份视图只为结果页的明细，取不到就用手上的摘要进结果页——不能停在「生成中」。
      await fetchFull(seq).catch(() => undefined);
      if (!viewCurrent(seq) || st.step !== 'running') return;
      st.step = 'result';
      bump();
      // Generated rows live in the API tree and the scenario list: the current tab must reload
      // in place and the others go stale — the page wires that via onDone.
      doneRef.current?.();
    } catch (err) {
      if (!viewCurrent(seq)) return;
      st.pollErrors += 1;
      if (st.pollErrors >= POLL_ERROR_LIMIT) fail(err);
    }
  }, [st, aiCall, viewCurrent, fail, stopPolling, stopTicker, fetchFull, abandonCancelled, refreshOnGenerated, bump]);

  /* ---------- 交给对话面板 ---------- */

  /** 弹窗已交给对话面板后的收尾观察：任务在服务端继续，这里只在后台等到落定——页面照常刷新；
   * 全成功（或取消）即丢弃任务，下次打开弹窗回到选择步；其余结局（部分失败 / 收尾失败 / 中断）
   * 留着任务，下次打开时 loadJob 接手展示明细。 */
  const watchDetached = useCallback(async (seq: number, jobId: string): Promise<void> => {
    let settledAt = 0;
    while (detachedRef.current === seq) {
      await new Promise<void>((resolve) => window.setTimeout(resolve, POLL_VISIBLE_MS));
      if (detachedRef.current !== seq) return;
      try {
        const res = (await aiCall('ai/job-get', { summary: true })) as { job?: unknown } | null;
        if (detachedRef.current !== seq) return;
        const job = asJob(res?.job);
        // 任务被替换 / 丢弃：没有可观察的了。
        if (!job || strOf(job.id) !== jobId) return;
        if (strOf(job.status) === 'running') {
          refreshOnGenerated(job);
          continue;
        }
        if (!job.applied && !job.applyError) {
          // runner 还在落已完成的批次：接着看；落不下来（与弹窗里的 settleStuck 同一上限）就留给弹窗。
          settledAt = settledAt || Date.now();
          if (Date.now() - settledAt <= SETTLE_WAIT_MS) continue;
          return;
        }
        detachedRef.current = null;
        doneRef.current?.();
        if (strOf(job.status) === 'cancelled' || jobFullySuccessful(job)) discardJob(jobId);
        return;
      } catch {
        // 瞬时失败：下一轮再看。
      }
    }
  }, [aiCall, discardJob, jobFullySuccessful, refreshOnGenerated]);

  /** 首个系统会话一出现就把过程交给宿主的 AI 对话面板：弹出并聚焦这条会话。弹窗已在发起时关闭
   * （发起即离场，统一其他插件口径），这里以「仍在后台观察这一任务」为准；面板打不开（没有
   * 对话权限 / 旧宿主 / 正在完整对话页）时经 onHandoffFailed 请宿主把监视弹窗带回来。 */
  const revealChatPanel = useCallback(async (seq: number, jobId: string): Promise<void> => {
    const active = (): boolean =>
      detachedRef.current === seq && st.step === 'running' && strOf(st.job?.id) === jobId;
    for (let waited = CHAT_WAIT_POLL_MS; waited <= CHAT_WAIT_MAX_MS; waited += CHAT_WAIT_POLL_MS) {
      await new Promise<void>((resolve) => window.setTimeout(resolve, CHAT_WAIT_POLL_MS));
      if (!active()) return;
      let job: AiJobView | null = null;
      try {
        const res = (await aiCall('ai/job-get', { summary: true })) as { job?: unknown } | null;
        job = asJob(res?.job);
      } catch {
        continue; // 瞬时失败：下一轮再看
      }
      if (!active()) return;
      // 任务已被替换，或没产出会话就离开了运行态（创建后被拒 / 被中断）：不再等。
      if (!job || strOf(job.id) !== jobId || strOf(job.status) !== 'running') return;
      const sessionId = firstChatSessionId(job);
      if (!sessionId) continue;
      const opened = await openChatSession(sessionId);
      if (!opened) {
        onHandoffFailedRef.current?.();
        return;
      }
      return;
    }
  }, [aiCall, st, watchDetached]);

  /* ---------- 动作 ---------- */

  /** 开始生成（系统执行）：直接创建服务端生成任务（ai/job-create，driver=server），由服务端
   * 任务执行器逐条独立回合生成并落库——每批在 AI 对话里是一条「系统 · 接口用例生成」会话。
   * 发起即离场（统一其他插件口径）：建任务成功立刻关掉弹窗并转入后台收尾观察（watchDetached），
   * 不再展示「生成中」阶段——首个系统会话出现时由 revealChatPanel 弹出宿主的 AI 对话面板，
   * 面板打不开时经 onHandoffFailed 请宿主把监视弹窗带回来。不经宿主主对话转交：不产生额外的
   * 用户会话，也不把通用对话提示词与 SOP 前置核查卷进生成；切走页面 / 关弹窗任务照常继续，
   * 重开时 loadJob 收养在途任务。 */
  const start = useCallback(async (): Promise<void> => {
    if (st.starting || !st.versionId) return;
    if (mode === 'cases' && !st.cases.length) {
      message.warning(tRef.current.aiNeedCases);
      return;
    }
    if (!st.apiPicked.size) {
      message.warning(tRef.current.aiNeedApi);
      return;
    }
    const jobMode = mode === 'cases' ? 'cases' : 'apis';
    // 弹窗选择的执行环境随任务落库：AI 保存后的自测（run_cases）按它执行；
    // 没选（或清空）时与升级前一致，按宿主回退（页面当前环境 / 默认环境）执行。
    const envId = st.envId !== null ? st.envId : envsRef.current.selectedEnv?.id || '';
    const payload: Record<string, unknown> = {
      mode: jobMode,
      apiIds: Array.from(st.apiPicked),
      projectVersionId: st.versionId,
      language: hostRef.current.lang,
    };
    if (envId) payload.environmentId = envId;
    if (jobMode === 'cases') {
      payload.cases = st.cases.map((item) => ({
        id: item.id,
        code: item.code,
        title: item.title,
        module: item.module,
        priority: item.priority,
        status: item.status,
        preconditions: item.preconditions,
        steps: item.steps,
        // 用快照自己的版本（缺省才回退当前版本）：混入的旧版本用例由 worker 的校验拒掉。
        versionId: item.versionId || st.versionId,
      }));
    }
    const seq = st.viewSeq;
    const versionId = st.versionId;
    st.starting = true;
    st.error = null;
    st.settledAt = 0;
    st.settleStuck = false;
    bump();
    try {
      const res = (await aiCall('ai/job-create', payload)) as { job?: unknown } | null;
      // 弹窗在 RPC 在途时被关闭或换了版本：服务端任务照常跑，但本页不再启动观察。
      if (!viewCurrent(seq) || st.versionId !== versionId) return;
      const job = asJob(res?.job);
      if (!job) throw new Error('job-create returned no job');
      st.job = job;
      generatedRef.current = 0;
      st.step = 'running';
      st.startedAt = Date.now();
      st.pollErrors = 0;
      startTicker();
      startPolling();
      // 统一其他插件口径：发起即离场——不再展示「生成中」阶段。弹窗立刻关闭并转入后台收尾
      // 观察（watchDetached），首个系统会话出现时由 revealChatPanel 弹出宿主 AI 对话面板；
      // 面板打不开时经 onHandoffFailed 请宿主把监视弹窗带回来。
      handedOffRef.current = true;
      detachedRef.current = seq;
      void watchDetached(seq, strOf(job.id));
      closeRef.current();
      void revealChatPanel(seq, strOf(job.id));
    } catch (err) {
      if (!viewCurrent(seq)) return;
      st.error = err;
      st.step = 'select';
    } finally {
      if (viewCurrent(seq) && st.versionId === versionId) {
        st.starting = false;
        bump();
      }
    }
  }, [st, mode, aiCall, viewCurrent, startTicker, startPolling, revealChatPanel, bump, message]);

  const cancel = useCallback(async (): Promise<void> => {
    const status = st.job ? strOf(st.job.status) : '';
    // A settled job's cancel is a server no-op; only a live / interrupted job can be stopped.
    if (!st.job || st.cancelling || (status !== 'running' && status !== 'interrupted')) return;
    const seq = st.viewSeq;
    st.cancelling = true;
    bump();
    try {
      const res = (await aiCall('ai/job-cancel', { jobId: strOf(st.job.id) })) as {
        job?: unknown;
      } | null;
      if (!viewCurrent(seq)) return;
      const job = asJob(res?.job);
      if (job) st.job = job;
      if (st.step === 'paused') {
        // The runner still applies the already-done batches of a cancelled job; observe that.
        st.step = 'running';
        st.settledAt = 0;
        st.settleStuck = false;
        startPolling();
      }
    } catch (err) {
      if (!viewCurrent(seq)) return;
      message.error(resolveError(err));
    } finally {
      if (viewCurrent(seq)) {
        st.cancelling = false;
        bump();
      }
    }
  }, [st, aiCall, viewCurrent, startPolling, bump, message]);

  const resume = useCallback(
    async (retryFailed: boolean): Promise<void> => {
      if (!st.job || st.starting) return;
      if (st.job.status === 'cancelled') {
        // Cancellation is terminal for resume; the user restarts instead (which discards the job).
        message.warning(tRef.current.aiCancelledPaused);
        return;
      }
      const seq = st.viewSeq;
      const versionId = st.versionId;
      st.starting = true;
      st.error = null;
      st.settledAt = 0;
      st.settleStuck = false;
      bump();
      try {
        const res = (await aiCall('ai/job-resume', {
          jobId: strOf(st.job.id),
          retryFailed,
        })) as { job?: unknown } | null;
        if (!viewCurrent(seq) || st.versionId !== versionId) return;
        const job = asJob(res?.job);
        if (job) st.job = job;
        st.step = 'running';
        st.pollErrors = 0;
        startTicker();
        startPolling();
      } catch (err) {
        if (!viewCurrent(seq) || st.versionId !== versionId) return;
        st.error = err;
      } finally {
        if (viewCurrent(seq) && st.versionId === versionId) {
          st.starting = false;
          bump();
        }
      }
    },
    [st, aiCall, viewCurrent, startTicker, startPolling, bump, message],
  );

  const restart = useCallback(async (): Promise<void> => {
    if (!st.job) {
      st.step = 'select';
      st.settledAt = 0;
      st.settleStuck = false;
      bump();
      return;
    }
    const copy = tRef.current;
    const ok = await confirmAsk({
      title: copy.aiRestartTitle,
      message: copy.aiRestartMsg,
      confirmLabel: copy.aiRestart,
      cancelLabel: copy.cancel,
    });
    if (!ok) return;
    try {
      // A settled / cancelled job can be discarded from any page of its owner.
      await aiCall('ai/job-discard', { jobId: strOf(st.job.id) });
    } catch (err) {
      message.error(resolveError(err));
      return;
    }
    stopPolling();
    stopTicker();
    st.viewSeq += 1;
    st.job = null;
    st.step = 'select';
    st.settledAt = 0;
    st.settleStuck = false;
    st.error = null;
    st.pollErrors = 0;
    bump();
  }, [st, aiCall, stopPolling, stopTicker, bump, confirmAsk, message]);

  /* ---------- 打开 / 关闭 / 范围切换 ---------- */

  /** 打开弹窗即重置视图（与原生 open() 相同的重置清单）；渲染期同步执行，避免旧状态闪一帧。 */
  const resetForOpen = (): void => {
    st.open = true;
    st.projectId = hostRef.current.projectId;
    st.versionId = hostRef.current.versionId;
    scopeKeyRef.current = `${st.projectId}|${st.versionId}|${hostRef.current.scopePref}`;
    st.step = 'select';
    st.error = null;
    st.job = null;
    st.starting = false;
    st.cancelling = false;
    st.envId = null;
    st.cases = [];
    st.apiPicked = new Set<string>();
    st.apiKeyword = '';
    st.apiKeywordInput = '';
    st.apiItems = [];
    st.apiModules = [];
    st.apiExpandedDirs = new Set<string>();
    st.apiTotal = 0;
    st.apiLoaded = false;
    st.apiError = null;
    st.pollErrors = 0;
    st.settledAt = 0;
    st.settleStuck = false;
    st.viewSeq += 1;
    // 重开是一次新视图：上一轮交给对话面板后的后台观察到此为止，在途任务由 loadJob 收养。
    handedOffRef.current = false;
    detachedRef.current = null;
  };

  if (open !== lastOpenRef.current) {
    lastOpenRef.current = open;
    if (open && hostRef.current.versionId) resetForOpen();
  }

  // 打开：探测提供方、拉接口清单，并恢复当前版本的进行中任务。
  useEffect(() => {
    if (!open) return undefined;
    if (!hostRef.current.versionId) {
      // 页头按钮已按 data-write 置灰，这里是兜底：没版本不打开。
      message.error(tRef.current.versionRequired);
      st.open = false;
      closeRef.current();
      return undefined;
    }
    // 重开时本 effect 的上一次清理（discardShown）刚把 st.open 关掉、跑在渲染期重置之后：
    // 这里重新断言会话开启，否则 viewCurrent 守卫会把整个新视图挡在门外。
    st.open = true;
    void probeProvider().then(() => {
      if (st.open) bump();
    });
    void loadApis();
    void loadJob();
    return () => {
      // 任务在服务端继续；关掉弹窗（含换范围的自关）只停止本页观察。
      stopPolling();
      stopTicker();
      if (debounceRef.current !== null) {
        window.clearTimeout(debounceRef.current);
        debounceRef.current = null;
      }
      setPickerOpen(false);
      // 交给对话面板后的自动关闭不算「不看了」：后台收尾观察接着跑（重开 / 换范围 / 卸载才停）。
      if (!handedOffRef.current) detachedRef.current = null;
      discardShown();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  // 范围（项目 / 版本 / 当前-全部）变了：与原生 reloadAll 一致关闭弹窗；任务由服务端继续。
  useEffect(() => {
    if (!open || !scopeKeyRef.current) return;
    const key = `${host.projectId}|${host.versionId}|${host.scopePref}`;
    if (key !== scopeKeyRef.current) {
      detachedRef.current = null;
      closeRef.current();
    }
  }, [open, host.projectId, host.versionId, host.scopePref]);

  useEffect(
    () => () => {
      stopPolling();
      stopTicker();
      detachedRef.current = null;
    },
    [stopPolling, stopTicker],
  );

  const handleSeedFile = async (file: File | null | undefined): Promise<void> => {
    if (!file) return;
    setSeedBusy(true);
    try {
      const info = await uploadFormFile(file);
      setSeedFiles((prev) => [
        ...prev.filter((item) => item.id !== info.id),
        { id: info.id, filename: info.filename },
      ]);
    } catch (err) {
      message.error(resolveError(err));
    } finally {
      setSeedBusy(false);
    }
  };

  /* ---------- 渲染 ---------- */

  const fileCopy = AI_FILE_COPY[host.lang] ?? AI_FILE_COPY.zh;
  const scenarioMode = mode === 'cases';
  const select = st.step === 'select';
  const job = st.job;
  const status = job ? strOf(job.status) : '';
  const progress = (job?.progress || {}) as AiJobProgress;
  const goTarget: NavigateTarget
    = strOf(job?.mode) === 'cases'
      ? 'scenarios'
      : strOf(job?.mode) === 'apis'
        ? 'apis'
        : scenarioMode
          ? 'scenarios'
          : 'apis';

  const goTo = (target: NavigateTarget): void => {
    onClose();
    onNavigate?.(target);
  };

  const generateDisabled = st.starting || !st.apiPicked.size || (scenarioMode && !st.cases.length);
  // 选择步的执行环境：未动过跟随页面当前环境；明确清空 = 不指定（占位提示回退行为）。
  const chosenEnvId: string | undefined
    = st.envId !== null ? st.envId || undefined : envs.selectedEnv?.id || undefined;
  const onEnvChange = (value: string | undefined): void => {
    st.envId = value ?? '';
    bump();
  };
  // 页脚按钮矩阵按 step × status 排列（照原生 renderAll / renderRun / renderResult / renderFoot）。
  const showResume
    = st.step === 'paused' && (status === 'interrupted' || status === 'done' || status === 'partial');
  const showCancel
    = st.step === 'running' || (st.step === 'paused' && (status === 'running' || status === 'interrupted'));
  const showRestart
    = st.step === 'result' || (st.step === 'paused' && (status === 'done' || status === 'partial'));
  const failedBatches = pnum(progress, 'failedBatches');
  const showRetryFailed = st.step === 'result' && (failedBatches > 0 || status === 'partial');
  // 「重试收尾」只在 resume 真的能再跑一批时有意义（有待跑或中断的批次）；全部批次都已完成的
  // 旧任务点它永远清不掉「未保存」标记，只保留「重新开始」（WHTEST-1472）。
  const rerunnable = pnum(progress, 'pendingBatches') + pnum(progress, 'interruptedBatches');
  const showRetrySave
    = st.step === 'result' && Boolean(job?.applyError) && status !== 'cancelled' && rerunnable > 0;

  const completedBatches = pnum(progress, 'doneBatches') + pnum(progress, 'failedBatches');
  const generatedCount = pnum(progress, 'scenarioCount') + pnum(progress, 'testItemCount');
  const rejectedRows: { name?: unknown; reason?: unknown }[]
    = Array.isArray(job?.rejected) ? (job?.rejected as { name?: unknown; reason?: unknown }[]).slice(0, REJECTED_SHOWN) : [];
  const rejectReason = (code: string): string => {
    const map = t.aiRejectReasons as Record<string, string>;
    return map[code] || map.other;
  };
  const modelNotes = strOf(job?.summary).trim();
  // 已取消的任务不进结果页（取消即终局回选择步），这里只剩 partial / 收尾失败两类状态行。
  let resultStatus = status === 'partial' ? t.aiPartial : '';
  if (job?.applyError) resultStatus = t.aiApplyError(strOf(job.applyError));
  else if (
    status === 'done'
    && !pnum(progress, 'scenarioCount')
    && !pnum(progress, 'testItemCount')
    && !pnum(progress, 'rejectedCount')
  ) {
    resultStatus = t.aiResultNothing;
  }

  /* ---------- 接口树：目录层级 + 只展示接口名（勾选即选，目录勾选整棵子树） ---------- */

  // 树结构与级联映射收口在共享构建器（pickTree）：与套件挑选、场景添加步骤同一套分组口径。
  const apiTree = useMemo(
    () => buildApiPickTree(st.apiItems, st.apiModules, st.apiKeyword, host.lang, st.apiTotal),
    [st.apiItems, st.apiModules, st.apiKeyword, st.apiTotal, host.lang],
  );

  const apiCheckedKeys: React.Key[] = [...st.apiPicked].map((id) => `a:${id}`);
  const apiExpandedKeys: React.Key[] = st.apiKeyword
    ? apiTree.allDirKeys
    : apiTree.allDirKeys.filter((key) => st.apiExpandedDirs.has(key.slice(2)));

  const onApiTreeExpand = (keys: React.Key[], info: { expanded: boolean; node: { key: React.Key } }): void => {
    const path = String(info.node.key).slice(2);
    if (info.expanded) st.apiExpandedDirs.add(path);
    else st.apiExpandedDirs.delete(path);
    bump();
  };

  // onCheck 回传级联后的全量 keys（目录键也在内）：重新推 picked 集合，目录键展开成子树全部接口。
  // 搜索视图过滤掉的已选接口不参与本次重算——勾选只治理当前可见的接口。
  const onApiTreeCheck = (checked: React.Key[] | { checked: React.Key[]; halfChecked: React.Key[] }): void => {
    const keys = Array.isArray(checked) ? checked : checked.checked;
    const visible = new Set(st.apiItems.map((item) => strOf(item.id)));
    const next = new Set([...st.apiPicked].filter((id) => !visible.has(id)));
    const seen = new Set<string>();
    const addApi = (id: string): void => {
      if (!id || seen.has(id)) return;
      seen.add(id);
      next.add(id);
    };
    for (const key of keys) {
      const k = String(key);
      if (k.startsWith('a:')) addApi(k.slice(2));
      else if (k.startsWith('d:')) for (const id of apiTree.dirLeafIds.get(k.slice(2)) ?? []) addApi(id);
    }
    st.apiPicked = next;
    bump();
  };

  // 行点击只对接口行生效（点行等价勾选）；目录行交给展开箭头与勾选框。
  const onApiTreeSelect = (_keys: React.Key[], info: { node: { key: React.Key } }): void => {
    const k = String(info.node.key);
    if (!k.startsWith('a:')) return;
    toggleApiId(k.slice(2), !st.apiPicked.has(k.slice(2)));
  };

  const renderApiNodeTitle = (node: DataNode): React.ReactNode => {
    const meta = apiTree.meta.get(String(node.key));
    if (!meta) return null;
    if (meta.kind === 'dir') {
      const label = meta.name || t.noModule;
      return (
        <span className="at-tree-row at-tree-row--dir">
          <span className="at-tree-name" title={label}>
            {label}
          </span>
          <span className="at-tree-count" title={t.aiApisLabel}>
            {meta.count || 0}
          </span>
        </span>
      );
    }
    if (meta.kind === 'api') {
      const name = strOf(meta.item?.name);
      return (
        <span className="at-tree-row at-tree-row--api">
          <span className="at-tree-name" title={name}>
            {name}
          </span>
        </span>
      );
    }
    if (meta.kind === 'truncated') {
      return (
        <span className="at-tree-hint" title={t.listTruncated(meta.total || 0)}>
          {t.listTruncated(meta.total || 0)}
        </span>
      );
    }
    return <span className="at-tree-hint">{t.groupNoApis}</span>;
  };

  const apiListBody = (): React.ReactNode => {
    if (st.apiError && !st.apiItems.length) {
      return (
        <EmptyData variant="plain" module="default" title={t.loadFailed} description={resolveError(st.apiError)}>
          <Button onClick={() => void loadApis()}>{t.retry}</Button>
        </EmptyData>
      );
    }
    if (st.apiLoading && !st.apiItems.length) {
      return (
        <div className="at-inline-loading" role="status">
          <Spin />
          <span>{t.loading}</span>
        </div>
      );
    }
    if (!st.apiItems.length) {
      return (
        <EmptyData variant="plain" module="default" title={t.aiNoApis} description={t.aiNoApisDesc} />
      );
    }
    return (
      <div className="at-ai-api-tree-host" ref={apiTreeHostCb}>
        <AppTree
          className="app-tree"
          checkable
          selectable
          multiple={false}
          // 无展开动画：选择树频繁展开收起，jsdom 测试里 CSS 过渡永不结束（与 test-cases 选择树同口径）。
          motion={false}
          height={apiTreeHeight > 0 ? apiTreeHeight : undefined}
          itemHeight={32}
          treeData={apiTree.nodes}
          titleRender={renderApiNodeTitle}
          expandedKeys={apiExpandedKeys}
          selectedKeys={[]}
          checkedKeys={apiCheckedKeys}
          onExpand={onApiTreeExpand}
          onSelect={onApiTreeSelect}
          onCheck={onApiTreeCheck}
          aria-label={t.aiApisLabel}
        />
      </div>
    );
  };

  return (
    <>
      {confirmDialog}
      <AppDialog
        open={open}
        onClose={onClose}
        title={scenarioMode ? t.aiTitleScenarios : t.aiTitleApis}
        size="lg"
        footer={
          select ? (
            <Space>
              <Button onClick={onClose}>{t.cancel}</Button>
              <Button
                type="primary"
                onClick={() => void start()}
                loading={st.starting}
                disabled={generateDisabled}
              >
                {t.aiStart}
              </Button>
            </Space>
          ) : st.step === 'running' ? (
            <Space>
              <Button onClick={onClose} disabled={st.starting}>
                {t.close}
              </Button>
              <Button
                danger
                onClick={() => void cancel()}
                loading={st.cancelling}
                disabled={st.starting}
              >
                {st.cancelling ? t.aiCanceling : t.aiCancel}
              </Button>
            </Space>
          ) : st.step === 'paused' ? (
            <Space>
              {showRestart ? (
                <Button onClick={() => void restart()} disabled={st.cancelling}>
                  {t.aiRestart}
                </Button>
              ) : null}
              <Button onClick={onClose} disabled={st.cancelling}>
                {t.close}
              </Button>
              {showResume ? (
                <Button
                  type="primary"
                  icon={<PlayCircleOutlined />}
                  onClick={() => void resume(false)}
                  disabled={st.cancelling}
                >
                  {t.aiResume}
                </Button>
              ) : null}
              {showCancel ? (
                <Button
                  danger
                  onClick={() => void cancel()}
                  loading={st.cancelling}
                >
                  {st.cancelling ? t.aiCanceling : t.aiCancel}
                </Button>
              ) : null}
            </Space>
          ) : (
            <Space>
              {showRestart ? (
                <Button onClick={() => void restart()}>{t.aiRestart}</Button>
              ) : null}
              {showRetrySave ? (
                <Button onClick={() => void resume(false)}>{t.aiRetrySave}</Button>
              ) : null}
              {showRetryFailed ? (
                <Button
                  icon={<ReloadOutlined />}
                  aria-label={t.aiRetryFailed}
                  onClick={() => void resume(true)}
                >
                  {t.aiRetryFailed}
                </Button>
              ) : null}
              <Button type="primary" onClick={onClose}>
                {t.close}
              </Button>
            </Space>
          )
        }
      >
        <div className="at-stack">
          {select ? (
            <>
              <div className="at-row at-ai-env-row">
                <span className="at-muted">{t.aiEnvLabel}</span>
                <Select
                  className="at-ai-env-select"
                  allowClear
                  placeholder={t.aiEnvPlaceholder}
                  aria-label={t.aiEnvLabel}
                  value={chosenEnvId}
                  onChange={onEnvChange}
                  options={envs.envs.map((env) => ({ value: env.id, label: env.name }))}
                  notFoundContent={t.envNoDefault}
                />
              </div>
              <section className="at-pane-section at-ai-section" data-testid="ai-seed-files">
                <div className="at-row">
                  <h3 className="at-section-title">{fileCopy.label}</h3>
                  <span className="at-spacer" />
                  <AppUpload
                    showUploadList={false}
                    multiple
                    disabled={seedBusy || st.starting}
                    beforeUpload={(chosen) => {
                      void handleSeedFile(chosen as unknown as File);
                      return false;
                    }}
                  >
                    <Button color="primary" disabled={seedBusy || st.starting} data-testid="ai-seed-upload">
                      {seedBusy ? fileCopy.uploading : fileCopy.choose}
                    </Button>
                  </AppUpload>
                </div>
                <p className="at-hint">{fileCopy.hint}</p>
                {seedFiles.length ? (
                  <div className="at-chips">
                    {seedFiles.map((item) => (
                      <span key={item.id} className="at-chip" title={fileCopy.uploaded(item.filename)}>
                        {item.filename}
                      </span>
                    ))}
                  </div>
                ) : null}
              </section>
              {scenarioMode ? (
                <section className="at-pane-section at-ai-section">
                  <div className="at-row">
                    <h3 className="at-section-title">{t.aiCasesLabel}</h3>
                    <span className="at-spacer" />
                    {st.providerAvailable ? (
                      <Button variant="text" color="default" onClick={openCasePicker}>
                        {t.aiPickCases}
                      </Button>
                    ) : null}
                  </div>
                  <div className="at-chips">
                    {st.cases.map((item) => (
                      <span key={item.id} className="at-chip at-ai-case-chip">
                        <span className="at-ellipsis" title={item.title}>
                          {item.title}
                        </span>
                        <Button
                          variant="text"
                          color="default"
                          icon={<AppIcon icon={X} size={14} />}
                          title={t.actionRemove}
                          aria-label={t.actionRemove}
                          onClick={() => removeCase(item.id)}
                        />
                      </span>
                    ))}
                  </div>
                  {!st.providerAvailable ? <p className="at-hint">{t.aiNoProvider}</p> : null}
                  {st.providerAvailable && !st.cases.length ? (
                    <p className="at-hint">{t.aiCasesEmpty}</p>
                  ) : null}
                </section>
              ) : null}
              <section className="at-pane-section at-ai-section">
                <div className="at-row">
                  <h3 className="at-section-title">
                    <span>{t.aiApisLabel}</span>
                    <span className="at-count">
                      {st.apiPicked.size ? t.aiSelectedApis(st.apiPicked.size) : t.aiApisEmpty}
                    </span>
                  </h3>
                  <span className="at-spacer" />
                  {st.apiLoading ? <Spin size="small" /> : null}
                </div>
                <div className="at-link-bar">
                  <AppSearch
                    className="at-picker-search"
                    block
                    type="search"
                    autoComplete="off"
                    spellCheck={false}
                    placeholder={t.aiSearchApis}
                    aria-label={t.aiSearchApis}
                    value={st.apiKeywordInput}
                    onChange={(e) => onApiSearchInput(e.target.value)}
                  />
                </div>
                <div className="at-pick-list at-ai-api-list at-ai-api-tree" role="group" aria-label={t.aiApisLabel}>
                  {apiListBody()}
                </div>
              </section>
            </>
          ) : null}

          {st.step === 'running' ? (
            <div style={{ textAlign: 'center', padding: 24 }}>
              <Spin />
              <Typography.Title level={5} style={{ marginBottom: 4 }}>
                {t.aiGenerating}
              </Typography.Title>
              <br />
              {pnum(progress, 'batchCount') > 0 ? (
                <Typography.Text type="secondary">
                  {t.aiProgress(completedBatches, pnum(progress, 'batchCount'), generatedCount)}
                </Typography.Text>
              ) : null}
            </div>
          ) : null}

          {st.step === 'paused' ? (
            <section className="at-pane-section at-ai-section">
              <p className="at-ai-status">
                {st.settleStuck ? t.aiSettleStuck : t.aiInterrupted}
              </p>
            </section>
          ) : null}

          {st.step === 'result' && job ? (
            <section className="at-pane-section at-ai-section">
              <h3 className="at-section-title">{t.aiResultTitle}</h3>
              <p className="at-ai-status">
                {t.aiResultSummary(pnum(progress, 'scenarioCount'), pnum(progress, 'testItemCount'))}
              </p>
              <p className="at-muted">{resultStatus}</p>
              <p className="at-muted">
                {pnum(progress, 'reusedCount') ? t.aiResultReused(pnum(progress, 'reusedCount')) : ''}
              </p>
              {rejectedRows.length ? (
                <div className="at-ai-rejected">
                  <p className="at-muted">
                    {t.aiResultRejected(pnum(progress, 'rejectedCount') || rejectedRows.length)}
                  </p>
                  {rejectedRows.map((row, index) => (
                    <div key={`r${index}`} className="at-ai-rejected-row">
                      <span className="at-ellipsis">{strOf(row.name) || '—'}</span>
                      <span className="at-muted">{rejectReason(strOf(row.reason))}</span>
                    </div>
                  ))}
                </div>
              ) : null}
              {modelNotes ? (
                <>
                  <p className="at-ai-model-notes-title">{t.aiResultModelNotes}</p>
                  <p className="at-ai-model-notes">{modelNotes}</p>
                </>
              ) : null}
              <p className="at-hint">{t.aiResultChatHint}</p>
              <div className="at-row at-ai-actions">
                {goTarget === 'scenarios' ? (
                  <Button onClick={() => goTo('scenarios')}>{t.aiGoScenarios}</Button>
                ) : null}
                {goTarget === 'apis' ? (
                  <Button onClick={() => goTo('apis')}>{t.aiGoTests}</Button>
                ) : null}
              </div>
            </section>
          ) : null}

          {st.error ? <Alert type="error" showIcon message={resolveError(st.error)} /> : null}
        </div>
      </AppDialog>
      <CasePickerModal
        open={pickerOpen}
        onClose={() => setPickerOpen(false)}
        onConfirm={(picked) => {
          if (st.open && pickerSeqRef.current === st.viewSeq) void addCases(picked);
        }}
        multiple
        title={t.aiCasePickTitle}
        hintKey="aiCasePickHint"
      />
    </>
  );
}
