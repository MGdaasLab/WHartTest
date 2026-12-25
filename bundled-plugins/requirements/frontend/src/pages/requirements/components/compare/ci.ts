import commitImpactModule from '../../utils/commitImpact.js';
import pageRunsModule from '../../utils/pageRuns.js';
import type { Language } from '../../../../types';
import type { ChangesetCommit, ChangesetData } from './types';

/**
 * utils/commitImpact.js 与 utils/pageRuns.js 的类型化门面：两个模块都是纯逻辑 JS（无类型注解），
 * 这里用一份严格的接口描述子集并做一次边界收口（unknown 进出），组件代码不接触 any。
 */

/* ---------- 提交影响分析（commitImpact.js） ---------- */

export interface ImpactFailure {
  step: 'prepare' | 'model' | 'save';
  action: string;
  kind: 'network' | 'timeout' | 'other';
  code: string;
  message: string;
}

export interface ImpactFileSummary {
  path: string;
  status: string;
  additions?: number;
  deletions?: number;
  binary?: boolean;
  segments?: number;
  patchTruncated?: boolean;
  previousPath?: string;
}

export interface ImpactSubject {
  repoName?: string;
  shortSha?: string;
  summary?: string;
  commitTime?: number | string | null;
  baseProjectVersionName?: string;
  targetProjectVersionName?: string;
  fileBasis?: string;
  evidence?: string;
  filesTruncated?: boolean;
  filesTotal?: number | null;
  fileCount?: number;
  patchFileCount?: number;
  binaryFileCount?: number;
  fallbackReason?: string;
  commitCountInRepo?: number;
  files?: ImpactFileSummary[];
  filesSummaryTruncated?: boolean;
}

export interface ImpactAnalysis {
  content?: string;
  model?: string;
  subject?: ImpactSubject;
  basis?: {
    coverage?: { stepCount?: number; batchCount?: number; missingSections?: string[] } | null;
  } | null;
}

export interface ImpactRowState {
  open: boolean;
  status: 'idle' | 'loading' | 'ready' | 'error';
  startedAt: number;
  analysis: ImpactAnalysis | null;
  error: string;
  seq: number;
  progress?: Record<string, unknown> | null;
  failure?: ImpactFailure;
}

export interface ImpactState {
  scope: string;
  seq: number;
  rows: Map<string, ImpactRowState>;
}

export interface ImpactProgressInfo {
  done?: number;
  total?: number;
  phase?: string;
}

/** 逐提交文件改动取数的证据形态（成功 / 退回口径都算结果，不抛错）。 */
export type FetchEvidence =
  | { ok: true; files: unknown[]; truncated: boolean; filesTotal?: number; truncationReason?: string }
  | { ok: false; code: string; reason?: string };

export interface BuildRequestInput {
  commit: ChangesetCommit;
  changeset: ChangesetData | null;
  basePvId: string;
  targetPvId: string;
  basePvName: string;
  targetPvName: string;
  lang: Language;
  force: boolean;
}

export interface AnalyzeOptions {
  request: Record<string, unknown>;
  fetch?: (target: { sha: string; repoId: string }) => Promise<FetchEvidence>;
  invoke: (action: string, method: 'GET' | 'POST', payload: Record<string, unknown>) => Promise<unknown>;
  aiComplete: (params: Record<string, unknown>) => Promise<{ text?: string; callId?: string }>;
  formatError: (err: unknown) => string;
  failedMessage: () => string;
  onProgress?: (info: ImpactProgressInfo) => void;
  now?: () => number;
}

/** 转交占位回读（WHTEST-1524 收尾）：只读已落库分析；不触发取数/模型/落库，失败回 null。 */
export interface ReadLandedAnalysisOptions {
  commit: ChangesetCommit;
  changeset: ChangesetData | null;
  basePvId: string;
  targetPvId: string;
  basePvName?: string;
  targetPvName?: string;
  lang?: Language;
  invoke: (action: string, method: 'GET' | 'POST', payload: Record<string, unknown>) => Promise<unknown>;
}

interface CommitImpactApi {
  keyOf(commit: { repoId?: unknown; repoName?: unknown; sha?: unknown }): string;
  shortSha(sha: unknown): string;
  commitIsoTime(commit: { commitTime?: unknown }): string;
  buildRequest(input: BuildRequestInput): Record<string, unknown>;
  createState(): ImpactState;
  syncScope(state: ImpactState, scope: string): boolean;
  row(state: ImpactState | null, key: string): ImpactRowState | null;
  isOpen(state: ImpactState, key: string): boolean;
  setOpen(state: ImpactState, key: string, open: boolean): boolean;
  prune(state: ImpactState, keys: string[]): number;
  analyze(state: ImpactState, key: string, options: AnalyzeOptions): Promise<'ready' | 'error' | 'stale'>;
  readLandedAnalysis(options: ReadLandedAnalysisOptions): Promise<Record<string, unknown> | null>;
  composeCopyText(subjectLines: string[], content: unknown): string;
  copyText(text: string, deps?: { navigator?: Navigator; document?: Document }): Promise<boolean>;
  fetchCommitChanges(
    bridge: { getCommitChanges?: (params: Record<string, unknown>) => Promise<unknown> } | null,
    commit: { sha?: unknown; repoId?: unknown },
    opts?: { lang?: Language },
  ): Promise<FetchEvidence>;
}

export const CI: CommitImpactApi = commitImpactModule as unknown as CommitImpactApi;

/* ---------- 进行中对照的落库恢复（pageRuns.js） ---------- */

export interface PageRunView {
  kind: string;
  runKey: string;
  status: string;
  progress: Record<string, unknown> | null;
  startedAt: string;
  updatedAtMs: number;
}

interface PageRunsApi {
  LEASE_MS: number;
  HEARTBEAT_MS: number;
  toMillis(value: unknown): number;
  normRun(row: unknown): PageRunView | null;
  isLiveRun(run: PageRunView | null, nowMs: number, leaseMs?: number): boolean;
  partitionRuns(rows: unknown, nowMs: number, leaseMs?: number): {
    live: PageRunView[];
    /** 过期行全集（终态行 + running 超租期的孤儿）。 */
    stale: PageRunView[];
    /** 终态行子集（done / failed / cancelled，对话侧工具回写）：先消费再清理，不当孤儿盲删。 */
    terminal: PageRunView[];
  };
  compareProgress(progress: unknown): { mode: 'full' | 'incremental'; documentId: string };
  restoredAlignRun(rows: unknown, runKey: string, nowMs: number, leaseMs?: number): PageRunView | null;
}

export const PR: PageRunsApi = pageRunsModule as unknown as PageRunsApi;
