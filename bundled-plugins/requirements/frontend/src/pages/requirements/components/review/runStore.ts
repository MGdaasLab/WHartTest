import { useSyncExternalStore } from 'react';
import type { Copy } from '../../../../i18n';
import { openChat, errMsg, formatAiError } from '../../../../api';
import { api } from '../../api';
import type { DocReviewData, DimRow } from './checks';
import { normalizeDimList, normalizeDocReviewData, strVal, asRecord } from './checks';
import pageRuns from '../../utils/pageRuns';
import analysisHandoff from '../../utils/analysisHandoff';
import type { Language } from '../../../../types';

/**
 * Module-scoped state for the document-review view (the React counterpart of the legacy
 * `state.runningDocReviews` / `state.reviewDimensions` / `state.docReviewState` block).
 *
 * It intentionally survives unmounts: since WHTEST-1524 the AI review itself is handed off to
 * the host chat, and the handed-off run entry keeps showing "running in chat" while the user
 * is back on the list; its doc_review page-run row follows the same lease / heartbeat rules
 * as before and is restored as a read-only "live elsewhere" entry on re-entry.
 */

export type DimTaskStatus = 'queued' | 'running' | 'done' | 'failed' | 'stopped';

export interface DimTask {
  id: string;
  name: string;
  description: string;
  status: DimTaskStatus;
  rawText: string;
  model: string;
  error: string;
}

export interface ReviewRunEntry {
  startedAt: number;
  concurrency: number;
  merging: boolean;
  mergeExisting: boolean;
  stopRequested: boolean;
  /** Restored entries run in another open page: no stop button, no heartbeat from here. */
  restored: boolean;
  persistedUpdatedAtMs?: number;
  tasks: DimTask[];
  /**
   * 转交对话执行（WHTEST-1524）：评审跑在对话里，本页的任务行不再本地推进——
   * 状态保持 queued，进度展示通道并入 handoffNotice 的转交提示串。
   */
  handedOff?: boolean;
  /** 转交后的可读提示串（复用 copy.analysisHandoffNotice）。 */
  handoffNotice?: string;
  /** 转交占位（review_job）的范围钥匙：终态轮询匹配与停止时的 cancelled 回写都靠它。 */
  handoffRunKey?: string;
  /** 发起转交那一刻的本地毫秒时钟：终态行只有晚于它才匹配本条目（挡住上一轮残留的 done 行）。 */
  handoffStartedAtMs?: number;
}

export type ToastTone = 'info' | 'success' | 'error' | 'warning';

export interface UiBridge {
  lang: Language;
  copy: Copy;
  toast: (message: string, tone: ToastTone) => void;
  docsChanged?: () => void;
  docName: (docId: string) => string;
}

/* ------------------------------------------------------------------ */
/* Reactive plumbing                                                   */
/* ------------------------------------------------------------------ */

let version = 0;
const listeners = new Set<() => void>();

function notify(): void {
  version += 1;
  for (const fn of listeners) fn();
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

function getVersion(): number {
  return version;
}

/** Re-render the calling component whenever the review store changes. */
export function useReviewStoreVersion(): number {
  return useSyncExternalStore(subscribe, getVersion);
}

/* ------------------------------------------------------------------ */
/* Review dimensions                                                   */
/* ------------------------------------------------------------------ */

let dims: DimRow[] = [];
let reviewConcurrency = 3;
let dimsLoaded = false;

function readItems(res: unknown): unknown[] {
  const rec = asRecord(res);
  if (!rec) return [];
  if (Array.isArray(rec.items)) return rec.items;
  if (Array.isArray(rec.dimensions)) return rec.dimensions;
  return [];
}

export function dimensionsSnapshot(): { dims: DimRow[]; concurrency: number; loaded: boolean } {
  return { dims, concurrency: reviewConcurrency, loaded: dimsLoaded };
}

export async function ensureDimensions(
  force: boolean,
  lang: Language,
  toastError?: (message: string) => void,
): Promise<DimRow[]> {
  if (dimsLoaded && !force) return dims;
  try {
    const res = await api.listReviewDimensions(lang);
    dims = normalizeDimList(readItems(res));
    const conc = Number(asRecord(res)?.concurrency);
    if (Number.isInteger(conc) && conc >= 1 && conc <= 6) reviewConcurrency = conc;
    dimsLoaded = true;
    notify();
  } catch (err) {
    if (force && toastError) toastError(errMsg(err) || 'Load failed');
  }
  return dims;
}

function replaceDims(res: unknown): void {
  const items = normalizeDimList(readItems(res));
  if (items.length) dims = items;
  notify();
}

export async function toggleDimension(
  dimId: string,
  nextEnabled: boolean,
  ui: Pick<UiBridge, 'toast'>,
): Promise<void> {
  const target = dims.find((d) => d.id === dimId);
  if (!target) return;
  const prev = target.enabled;
  target.enabled = nextEnabled;
  notify();
  try {
    const res = await api.updateReviewDimension({ id: dimId, enabled: nextEnabled });
    replaceDims(res);
  } catch (err) {
    target.enabled = prev;
    notify();
    ui.toast(errMsg(err), 'error');
  }
}

export async function saveDimensionEdit(
  dimId: string,
  name: string,
  description: string,
  ui: Pick<UiBridge, 'toast' | 'copy'>,
): Promise<boolean> {
  try {
    const res = await api.updateReviewDimension({ id: dimId, name, description });
    replaceDims(res);
    ui.toast(ui.copy.savedOk, 'success');
    return true;
  } catch (err) {
    ui.toast(errMsg(err), 'error');
    return false;
  }
}

export async function addDimension(
  name: string,
  description: string,
  lang: Language,
  ui: Pick<UiBridge, 'toast' | 'copy'>,
): Promise<boolean> {
  try {
    const res = await api.createReviewDimension({ name, description, enabled: true, language: lang });
    replaceDims(res);
    ui.toast(ui.copy.dimAddedOk, 'success');
    return true;
  } catch (err) {
    ui.toast(errMsg(err), 'error');
    return false;
  }
}

export async function removeDimension(
  dimId: string,
  ui: Pick<UiBridge, 'toast' | 'copy'>,
): Promise<void> {
  try {
    const res = await api.deleteReviewDimension(dimId);
    replaceDims(res);
    ui.toast(ui.copy.dimDeletedOk, 'success');
  } catch (err) {
    ui.toast(errMsg(err), 'error');
  }
}

export async function resetDimensions(
  lang: Language,
  ui: Pick<UiBridge, 'toast' | 'copy'>,
): Promise<void> {
  try {
    const res = await api.resetReviewDimensions(lang);
    replaceDims(res);
    ui.toast(ui.copy.dimResetOk, 'success');
  } catch (err) {
    ui.toast(errMsg(err), 'error');
  }
}

export async function setConcurrency(
  next: number,
  ui: Pick<UiBridge, 'toast' | 'copy'>,
): Promise<void> {
  if (!Number.isInteger(next) || next < 1 || next > 6) return;
  const prev = reviewConcurrency;
  reviewConcurrency = next;
  notify();
  try {
    const res = asRecord(await api.setReviewConcurrency(next));
    const saved = Number(res?.concurrency);
    if (Number.isInteger(saved) && saved >= 1 && saved <= 6) reviewConcurrency = saved;
    notify();
    ui.toast(ui.copy.reviewConcurrencySaved(reviewConcurrency), 'success');
  } catch (err) {
    reviewConcurrency = prev;
    notify();
    ui.toast(errMsg(err), 'error');
  }
}

/* ------------------------------------------------------------------ */
/* Loaded review data & errors (keyed per document)                     */
/* ------------------------------------------------------------------ */

const dataByDoc = new Map<string, DocReviewData>();
const loadSeqByDoc = new Map<string, number>();
const loadingByDoc = new Set<string>();
const loadErrorByDoc = new Map<string, string>();
const errorsByDoc = new Map<string, string>();
let lastOpenedDocId = '';

export function getDocReviewData(docId: string): DocReviewData | null {
  return dataByDoc.get(docId) || null;
}

export function getLoadError(docId: string): string {
  return loadErrorByDoc.get(docId) || '';
}

export function isLoadingDocReview(docId: string): boolean {
  return loadingByDoc.has(docId);
}

export function getReviewError(docId: string): string {
  return errorsByDoc.get(docId) || '';
}

export function lastDocId(): string {
  return lastOpenedDocId;
}

export function setLastDocId(docId: string): void {
  lastOpenedDocId = docId;
}

export async function loadDocReview(docId: string, lang: Language): Promise<void> {
  if (!docId || runningRuns.has(docId)) return;
  const seq = (loadSeqByDoc.get(docId) || 0) + 1;
  loadSeqByDoc.set(docId, seq);
  loadingByDoc.add(docId);
  loadErrorByDoc.delete(docId);
  notify();
  try {
    const [data] = await Promise.all([api.getDocReview(docId), ensureDimensions(false, lang)]);
    if (loadSeqByDoc.get(docId) !== seq) return;
    dataByDoc.set(docId, normalizeDocReviewData(data));
    loadingByDoc.delete(docId);
    notify();
  } catch (err) {
    if (loadSeqByDoc.get(docId) !== seq) return;
    loadingByDoc.delete(docId);
    loadErrorByDoc.set(docId, errMsg(err) || 'Load failed');
    notify();
  }
}

/* ------------------------------------------------------------------ */
/* Running reviews: in-page registry + page-run persistence            */
/* ------------------------------------------------------------------ */

const runningRuns = new Map<string, ReviewRunEntry>();

/**
 * 转交终态（t-1135）：对话侧评审工具收尾把 review_job 占位回写终态后，页面轮询读到即把
 * 该文档的运行条目收敛成这里的终态展示信息（done → 拉取报告；failed / cancelled → 横幅 + 重试入口）。
 * 终态与运行条目分开放：条目一移除，评审按钮 / 徽标立即恢复可用，横幅保留到用户处理。
 */
export interface ReviewHandoffFinished {
  status: 'done' | 'failed' | 'cancelled';
  message: string;
  at: number;
}

const finishedByDoc = new Map<string, ReviewHandoffFinished>();
const uiByDoc = new Map<string, UiBridge>();

export function getHandoffFinished(docId: string): ReviewHandoffFinished | null {
  return finishedByDoc.get(docId) || null;
}

export function dismissHandoffFinished(docId: string): void {
  if (finishedByDoc.delete(docId)) notify();
}

let serverNowMs = 0;
let fetchedAt = 0;

function pageRunsNow(): number {
  return serverNowMs > 0 ? serverNowMs + Math.max(0, Date.now() - fetchedAt) : Date.now();
}

export function runningEntry(docId: string): ReviewRunEntry | null {
  return runningRuns.get(docId) || null;
}

export function isReviewRunning(docId: string): boolean {
  return runningRuns.has(docId);
}

/** Doc ids with a live review run (own or restored) — the docs list "reviewing" badge source. */
export function listRunningDocReviewIds(): string[] {
  return Array.from(runningRuns.keys());
}

export function stopDocReview(docId: string): void {
  const run = runningRuns.get(docId);
  if (!run) return;
  // 恢复条目不在本页执行（他人页 / 已关闭发起页 / 对话侧）：停止够不到发起方，若按转交口径
  // 回写 cancelled 终态，反而会误杀对话里正在跑的评审——一律忽略。
  if (run.restored) return;
  if (run.handedOff) {
    // 转交后的评审跑在对话里，本页停止不了它：这里的「停止」只停止本页跟踪——
    // 撤掉运行条目与 doc_review 占位并停掉心跳续期；review_job 转交占位不再留给租期自然过期，
    // 而是回写 cancelled 终态（t-1135，尽力而为）：页面轮询读到即展示「已取消」而非永远排队，
    // 对话侧照常执行并落库（其后续 running 回写不会复活终态行，store 层收口）。
    runningRuns.delete(docId);
    dropRunRow(docId);
    if (run.handoffRunKey) {
      // 文案由视图层按语言渲染（本函数不持有 copy）；message 留空走「已取消」默认说明。
      finishedByDoc.set(docId, { status: 'cancelled', message: '', at: Date.now() });
      void api
        .savePageRun({ kind: 'review_job', runKey: run.handoffRunKey, status: 'cancelled' })
        .catch(() => undefined);
    }
    syncHeartbeat();
    notify();
    return;
  }
  if (!run.merging && !run.restored && !run.stopRequested) {
    run.stopRequested = true;
    notify();
  }
}

function persistRun(docId: string): void {
  const entry = runningRuns.get(docId);
  if (!entry || entry.restored) return;
  void api
    .savePageRun({ kind: 'doc_review', runKey: docId, progress: pageRuns.reviewProgressPayload(entry) })
    .catch(() => undefined);
}

function dropRunRow(docId: string): void {
  void api.deletePageRun('doc_review', docId).catch(() => undefined);
}

let heartbeatTimer: number | null = null;
let heartbeatInFlight: Promise<unknown> | null = null;

function syncHeartbeat(): void {
  const hasOwn = Array.from(runningRuns.values()).some((r) => !r.restored);
  if (!hasOwn) {
    if (heartbeatTimer !== null) {
      window.clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }
    return;
  }
  if (heartbeatTimer === null) {
    heartbeatTimer = window.setInterval(() => {
      void heartbeat();
    }, pageRuns.HEARTBEAT_MS);
  }
}

async function heartbeat(): Promise<void> {
  if (heartbeatInFlight) return;
  const beats: Promise<unknown>[] = [];
  for (const [docId, run] of runningRuns) {
    if (run.restored) continue;
    beats.push(
      api
        .savePageRun({ kind: 'doc_review', runKey: docId, progress: pageRuns.reviewProgressPayload(run) })
        .catch(() => undefined),
    );
  }
  if (!beats.length) {
    syncHeartbeat();
    return;
  }
  heartbeatInFlight = Promise.all(beats).finally(() => {
    heartbeatInFlight = null;
  });
  await heartbeatInFlight;
  // 转交终态轮询（t-1135）：发起页存活期间每拍顺带读一次 review_job 占位，
  // 对话侧工具回写的 done / failed / cancelled 终态在 ≤1 个心跳周期内被页面看到。
  void pollHandoffTerminals();
}

let restoredRecheckTimer: number | null = null;

/** 终态匹配的本地时钟容差：挡服务器 / 浏览器时钟漂移；上一轮残留行的 updated_at 必然更早。 */
const HANDOFF_FINISH_CLOCK_SKEW_MS = 60 * 1000;

/**
 * 把转交运行条目收敛为终态展示（t-1135）：撤条目（评审按钮 / 徽标立即恢复）+ 删 doc_review
 * 心跳行 + 记录终态横幅信息；done 时拉一次评审数据让报告直接呈现，并 toast + 刷新文档列表
 * （reviewStatus 徽标）。
 */
function applyHandoffFinish(
  docId: string,
  status: 'done' | 'failed' | 'cancelled',
  progress: Record<string, unknown> | null,
): boolean {
  const entry = runningRuns.get(docId);
  if (!entry || !entry.handedOff || entry.restored) return false;
  runningRuns.delete(docId);
  dropRunRow(docId);
  finishedByDoc.set(docId, {
    status,
    message: strVal(progress?.error),
    at: Date.now(),
  });
  const ui = uiByDoc.get(docId);
  uiByDoc.delete(docId);
  void loadDocReview(docId, ui?.lang || 'zh');
  syncHeartbeat();
  if (status === 'done') {
    const doneToast = ui?.copy.reviewFinishDoneToast;
    if (doneToast) ui?.toast(doneToast, 'success');
  }
  ui?.docsChanged?.();
  notify();
  return true;
}

/**
 * 转交终态轮询（t-1135）：读 review_job 占位行，找到本页发起条目对应行的 done / failed /
 * cancelled 终态即收敛展示。匹配键 = runKey（发起时记下）∧ progress.docId ∧ 行的
 * updated_at 晚于发起时刻（时钟容差见 HANDOFF_FINISH_CLOCK_SKEW_MS）——上一轮已终态的
 * 残行不会被误当成新一轮的完成信号。
 */
async function pollHandoffTerminals(): Promise<void> {
  const targets = Array.from(runningRuns.entries()).filter(
    ([, run]) => run.handedOff && !run.restored && run.handoffRunKey,
  );
  if (!targets.length) return;
  let rows: unknown[] = [];
  try {
    const res = asRecord(await api.pageRuns({ kind: 'review_job' }));
    serverNowMs = pageRuns.toMillis(res?.serverNow);
    fetchedAt = Date.now();
    rows = Array.isArray(res?.runs) ? res.runs : [];
  } catch {
    return;
  }
  for (const [docId, entry] of targets) {
    const current = runningRuns.get(docId);
    if (!current || current !== entry) continue;
    const startedAt = entry.handoffStartedAtMs || 0;
    const hit = rows.find((raw) => {
      const row = asRecord(raw);
      if (!row) return false;
      if (strVal(row.kind) !== 'review_job' || strVal(row.runKey) !== entry.handoffRunKey) return false;
      const status = strVal(row.status);
      if (status !== 'done' && status !== 'failed' && status !== 'cancelled') return false;
      const progress = asRecord(row.progress);
      if (strVal(progress?.docId) !== docId) return false;
      const updatedMs = pageRuns.toMillis(row.updatedAt);
      // 行的回写时间必须晚于本轮发起（含时钟容差）：上一轮残留的终态行不会误匹配
      return updatedMs > 0 && updatedMs >= startedAt - HANDOFF_FINISH_CLOCK_SKEW_MS;
    });
    if (!hit) continue;
    const row = asRecord(hit);
    const status = strVal(row?.status) as 'done' | 'failed' | 'cancelled';
    applyHandoffFinish(docId, status, asRecord(row?.progress));
  }
}

/**
 * 占位行可能刚被别人改写终态——平台在转交回合结束时收口（会话被 AI 对话面板停止、模型出错、
 * 没执行就结束；对话侧工具回写失败同理）——宿主经 host.dataChanged 唤醒页面时立刻重读一次：
 * 「评审中」随会话停止即时收敛，不等下一次心跳（20 秒）或租期（150 秒）。
 */
export async function refreshHandoffRuns(): Promise<void> {
  await Promise.all([pollHandoffTerminals(), restorePageRuns()]);
}

function armRestoredRecheck(): void {
  if (restoredRecheckTimer !== null) {
    window.clearTimeout(restoredRecheckTimer);
    restoredRecheckTimer = null;
  }
  let earliest = 0;
  for (const run of runningRuns.values()) {
    if (!run.restored || !run.persistedUpdatedAtMs) continue;
    const due = run.persistedUpdatedAtMs + pageRuns.LEASE_MS - Date.now() + 1000;
    if (earliest === 0 || due < earliest) earliest = due;
  }
  if (!earliest) return;
  restoredRecheckTimer = window.setTimeout(() => {
    restoredRecheckTimer = null;
    void restorePageRuns();
  }, Math.max(1000, earliest));
}

/**
 * Pull the plugin page-run store and restore live rows as read-only entries:
 * doc_review heartbeat rows (this or another open requirements page started them) with their
 * dimension tasks, plus live review_job handoff placeholders (the review is running in chat,
 * kept renewed by the chat-side tool) without task details. Orphan rows past their lease are
 * dropped; restored entries vanish with their row on the next pull.
 */
export async function restorePageRuns(): Promise<void> {
  let runs: unknown[] = [];
  try {
    const res = asRecord(await api.pageRuns({}));
    if (!res || !Array.isArray(res.runs)) return;
    serverNowMs = pageRuns.toMillis(res.serverNow);
    fetchedAt = Date.now();
    runs = res.runs;
  } catch {
    return;
  }
  const { live, stale } = pageRuns.partitionRuns(runs, pageRunsNow());
  for (const run of stale) {
    if (run.kind === 'doc_review') dropRunRow(run.runKey);
  }
  // 转交终态回看（评审完成仍显示评审中的修复）：发起页关闭后再进来，doc_review 心跳行还在
  // 租期内会被恢复成「评审中」，而对话侧评审工具其实早已回写 review_job 终态（done / failed /
  // cancelled）并落库报告——恢复时先按 docId 收一遍 review_job 终态，晚于心跳行最近一次续租
  // （含时钟容差）的终态即「这轮已经结束」：不再恢复成运行条目，顺手删掉残留心跳行，并按 t-1135
  // 同款语义记一条终态横幅（done → 报告已在下方呈现；failed / cancelled → 失败说明 + 重试入口）。
  const terminalByDoc = new Map<string, { status: 'done' | 'failed' | 'cancelled'; message: string; atMs: number }>();
  for (const run of [...live, ...stale]) {
    if (run.kind !== 'review_job') continue;
    const status = run.status as 'done' | 'failed' | 'cancelled';
    if (status !== 'done' && status !== 'failed' && status !== 'cancelled') continue;
    const docId = strVal(asRecord(run.progress)?.docId);
    if (!docId) continue;
    const prev = terminalByDoc.get(docId);
    if (!prev || run.updatedAtMs > prev.atMs) {
      terminalByDoc.set(docId, { status, message: strVal(asRecord(run.progress)?.error), atMs: run.updatedAtMs });
    }
  }
  const liveReview = new Set<string>();
  let changed = false;
  for (const run of live) {
    if (run.kind !== 'doc_review') continue;
    const terminal = terminalByDoc.get(run.runKey);
    if (terminal && terminal.atMs >= run.updatedAtMs - HANDOFF_FINISH_CLOCK_SKEW_MS) {
      // 评审已收尾：心跳行是已关闭发起页的残留，收敛而不是恢复成「评审中」。
      dropRunRow(run.runKey);
      if (!finishedByDoc.has(run.runKey)) {
        finishedByDoc.set(run.runKey, { status: terminal.status, message: terminal.message, at: Date.now() });
      }
      changed = true;
      continue;
    }
    liveReview.add(run.runKey);
    const own = runningRuns.get(run.runKey);
    if (own && !own.restored) continue; // this page runs it: memory wins
    const entry = pageRuns.restoredReviewEntry(run) as unknown as
      | (Omit<ReviewRunEntry, 'restored' | 'persistedUpdatedAtMs'> & { restored?: boolean })
      | null;
    if (!entry || !Array.isArray(entry.tasks) || !entry.tasks.length) {
      dropRunRow(run.runKey);
      continue;
    }
    runningRuns.set(run.runKey, {
      ...entry,
      restored: true,
      persistedUpdatedAtMs: run.updatedAtMs,
    });
    changed = true;
  }
  // 转交占位恢复（切项目 / 关发起页回来不丢「评审中」）：发起页销毁后 doc_review 心跳停更，
  // 超过租期恢复不出条目；而 review_job 转交占位由对话侧工具在维度收齐前持续回写续租（t-1135），
  // 评审仍在对话里跑时该行保持存活——live 即恢复成一个只读 restored 条目（占位里没有维度任务
  // 明细，tasks 留空：徽标 / 头部「评审中」入口 / 防重入够用，DocReviewView 按恢复口径只读展示）。
  // 本页自有条目优先（内存即事实）；已有恢复条目只刷新租期时钟，让到期重查跟上对话侧续租——
  // 不刷新会卡在旧时钟上反复到期重查。
  for (const run of live) {
    if (run.kind !== 'review_job') continue;
    const docId = strVal(asRecord(run.progress)?.docId);
    if (!docId) continue;
    // 占位存活即记入本轮 live 集：对应恢复条目（新恢复的或上一轮恢复的）不被末尾清理扫掉。
    liveReview.add(docId);
    const own = runningRuns.get(docId);
    if (own) {
      if (own.restored && own.persistedUpdatedAtMs !== run.updatedAtMs) {
        own.persistedUpdatedAtMs = run.updatedAtMs;
        changed = true;
      }
      continue;
    }
    runningRuns.set(docId, {
      startedAt: pageRuns.toMillis(run.startedAt) || run.updatedAtMs || Date.now(),
      concurrency: 0,
      merging: false,
      mergeExisting: false,
      stopRequested: false,
      restored: true,
      persistedUpdatedAtMs: run.updatedAtMs,
      handedOff: true,
      handoffRunKey: run.runKey,
      tasks: [],
    });
    changed = true;
  }
  for (const key of Array.from(runningRuns.keys())) {
    const entry = runningRuns.get(key);
    if (entry && entry.restored && !liveReview.has(key)) {
      runningRuns.delete(key);
      changed = true;
    }
  }
  if (changed) {
    armRestoredRecheck();
    notify();
  }
}

/* ------------------------------------------------------------------ */
/* AI review orchestration                                             */
/* ------------------------------------------------------------------ */

function aiErr(err: unknown, copy: Copy): string {
  return formatAiError(err, {
    aiStopped: copy.aiStopped,
    aiCancelled: copy.aiCancelled,
    aiTimeout: copy.aiTimeout,
    aiModelConfigHint: copy.aiModelConfigHint,
  });
}

export interface StartReviewOptions {
  docId: string;
  dimensionIds?: string[];
  mergeExisting?: boolean;
  ui: UiBridge;
}

// 防重入闸门（splitHandoff 同款）：评审转交是异步链路（查占位 → acquire → openChat），
// 连点 / 双入口并发只允许第一次转交；入参检查 + runningRuns 命中即返回。
const reviewHandoffGate = analysisHandoff.createGate();

/**
 * WHTEST-1524 全量转交：文档评审不再由页面逐维度自跑（逐维度 prepare → 模型调用 → 汇总落库），
 * 改为组装参数数据段 + 指令模板 → 服务端原子 acquire 占位（review_job）→ openChat 自动发送；
 * 逐维度调用与整份落库都由对话侧工具 wharttest__requirement_review_generate 完成，切走
 * iframe 不丢结果。落库口径（t-1212）：mergeExisting（重跑部分 / 失败维度）逐维度调用、
 * 工具按维度合并进既有报告；整份重跑（无 merge）不带 dimensionId 一次整份调用、整份替换
 * 重置既有报告——「全量=重置；增量维度=合并」两端同口径。
 * 页面登记 handed-off 运行条目（任务保持 queued、描述并入转交提示串）供本页与其它打开页面
 * 展示「已在对话中执行」；doc_review 占位与心跳 / 租期机制照旧，iframe 销毁后占位随租期
 * 过期被清理。
 */
export async function startDocAiReview(options: StartReviewOptions): Promise<void> {
  const { docId, ui } = options;
  const copy = ui.copy;
  if (!docId || runningRuns.has(docId)) return;
  if (!reviewHandoffGate.enter()) return; // 防重入：连点只转交一次
  try {
    await ensureDimensions(false, ui.lang);
    const requested = (options.dimensionIds || [])
      .map((id) => strVal(id).trim())
      .filter(Boolean);
    const requestedSet = requested.length ? new Set(requested) : null;
    const targetDims = requestedSet ? dims.filter((d) => requestedSet.has(d.id)) : dims.filter((d) => d.enabled);
    if (!targetDims.length) {
      ui.toast(copy.dimAtLeastOneHint, 'error');
      return;
    }

    const existing = dataByDoc.get(docId);
    const hasExistingReview = Boolean(existing && existing.review);
    const mergeExisting = Boolean(options.mergeExisting && hasExistingReview);

    const dimensionIds = targetDims.map((d) => d.id);
    const runKey = analysisHandoff.runKey('review', [docId, [...dimensionIds].sort().join('_')]);

    // 跨页并发防护（WHTEST-1385 同判据）：同范围已有存活 review_job 占位即拒绝。拉取失败
    // 不拦正常流程——对话侧工具还有一道按同构钥匙判定的防护兜底。
    let rows: unknown[] = [];
    try {
      const res = asRecord(await api.pageRuns({ kind: 'review_job' }));
      serverNowMs = pageRuns.toMillis(res?.serverNow);
      fetchedAt = Date.now();
      rows = Array.isArray(res?.runs) ? res.runs : [];
    } catch {
      rows = [];
    }
    const liveSameScope = pageRuns.partitionRuns(rows, pageRunsNow()).live.find(
      (run: { kind: string; runKey: string }) => run.kind === 'review_job' && run.runKey === runKey,
    );
    if (liveSameScope) {
      ui.toast(copy.analysisHandoffBusy, 'error');
      return;
    }
    // WHTEST-1402 同口径：查询与写入之间的竞态窗口由服务端原子 acquire 收口——busy 即对方刚抢先占位。
    // 转交引用页面自生成、登记时随占位行落库（progress.handoffId）：会话 handoffRef 与占位行
    // 从出生起就是同一条链接，停止 / 出错时平台按引用收口必然找得到这一行。
    const handoffRef = analysisHandoff.newHandoffRef();
    const handoffStartedAtMs = Date.now();
    const saved = asRecord(
      await api
        .savePageRun({
          kind: 'review_job',
          runKey,
          progress: { docId, dimensionIds, handoffId: handoffRef, handoffPending: true },
          acquire: true,
        })
        .catch(() => null),
    );
    if (saved && saved.busy === true) {
      ui.toast(copy.analysisHandoffBusy, 'error');
      return;
    }

    // mergeExisting（重跑部分 / 失败维度）→ 逐维度调用合并；整份重跑 → 一次不带 dimensionId
    // 的整份调用（整份替换重置）。口径与对话侧工具落库语义一致（t-1212）。
    const prompt = analysisHandoff.buildPrompt(
      'review',
      [
        ['tool', 'wharttest__requirement_review_generate'],
        ['documentId', docId],
        ['language', ui.lang],
      ],
      [{ label: 'reviewDimensions', items: targetDims.map((d) => ({ name: d.name, id: d.id })) }],
      mergeExisting ? copy.reviewHandoffPrompt : copy.reviewHandoffPromptFull,
    );

    try {
      await openChat(prompt, true, {
        title: ui.lang === 'en' ? 'AI document review' : 'AI 文档评审',
        tools: ['wharttest__requirement_review_generate'],
        ref: handoffRef,
      });
    } catch (err) {
      // 宿主拒绝（apiAllowlist 未生效 / 旧宿主）时如实报错，不本地兜底；转交未成功撤掉占位。
      ui.toast(errMsg(err) || aiErr(err, copy), 'error');
      void api.deletePageRun('review_job', runKey).catch(() => undefined);
      return;
    }

    // 登记 handed-off 运行条目：任务行不再本地跑（状态保持 queued），维度描述并入转交提示串
    // （analysisHandoffNotice）——DocReviewView 沿用现有通道即可透传展示，无需新字段。
    const notice = copy.analysisHandoffNotice;
    const entry: ReviewRunEntry = {
      startedAt: Date.now(),
      concurrency: 0,
      merging: false,
      mergeExisting,
      stopRequested: false,
      restored: false,
      handedOff: true,
      handoffNotice: notice,
      handoffRunKey: runKey,
      handoffStartedAtMs,
      tasks: targetDims.map((d) => ({
        id: d.id,
        name: d.name,
        description: notice,
        status: 'queued',
        rawText: '',
        model: '',
        error: '',
      })),
    };
    // 新一轮发起清掉上一轮的终态横幅；登记 ui 供终态收敛时 toast / 刷新文档列表用。
    finishedByDoc.delete(docId);
    uiByDoc.set(docId, ui);
    runningRuns.set(docId, entry);
    errorsByDoc.delete(docId);
    persistRun(docId);
    syncHeartbeat();
    ui.toast(copy.analysisHandoffToast, 'success');
    ui.docsChanged?.();
    notify();
  } finally {
    reviewHandoffGate.release();
  }
}
