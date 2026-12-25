import type { RequirementDocVersion } from '../../../../types';

/**
 * 变更对照工作台的领域类型与服务端响应归一化。
 *
 * 服务端响应在边界处归一化后再进组件状态（对齐 FRONTEND-PLUGIN-CONTRACT §7）；
 * 对照报告 alignReport 在状态里保留原始 Record（保存时原样回传，不丢字段），
 * 渲染所需的强类型视图由 asAlignReport / asAlignRecord 派生。
 */

export type SubView = 'doc' | 'code' | 'align';
export type AlignMode = 'incremental' | 'full';
export type DiffLayout = 'split' | 'unified';
export type CodeTab = 'commits' | 'files' | 'doc';
export type DocLocalTab = 'sections' | 'docAi';

/* ---------- documents/diff ---------- */

export interface DiffUnifiedRow {
  kind: string;
  oldLineNo: unknown;
  newLineNo: unknown;
  text: unknown;
}

export interface DiffSideRow {
  kind: string;
  leftLineNo: unknown;
  leftText: unknown;
  rightLineNo: unknown;
  rightText: unknown;
}

export interface DocDiffData {
  addedLines: number;
  removedLines: number;
  changeKind: string;
  changeRatio: number | string;
  sectionChanges: { added: string[]; modified: string[]; removed: string[] };
  unified: DiffUnifiedRow[];
  sideBySide: DiffSideRow[];
}

/* ---------- host.project.changeset ---------- */

export interface ChangesetFile {
  path: string;
  status: string;
  repoId?: string;
  repoName?: string;
}

export interface ChangesetCommit {
  sha: string;
  summary: string;
  repoId?: string;
  repoName?: string;
  commitTime: number | string | null;
  parents: unknown[];
}

export interface ChangesetSummary {
  commits: number;
  files: number;
  contributors: number;
}

export interface ChangesetFailure {
  repoName: string;
  errorMessage: string;
}

export interface ChangesetData {
  status: string;
  truncated: boolean;
  summary: ChangesetSummary | null;
  commits: ChangesetCommit[];
  files: ChangesetFile[];
  failed: ChangesetFailure[];
}

/* ---------- host.project.changeDoc ---------- */

export interface ChangeDocData {
  doc: { content: string; model: string } | null;
}

/* ---------- 需求变更的 AI 差异分析 ---------- */

export interface DocAiState {
  key: string;
  loading: boolean;
  text: string;
  model: string;
  error: string;
  /** 转交占位（WHTEST-1524）：分析在对话里进行，text 只是提示语；产物落库后由信号核对回填。 */
  handoffPending?: boolean;
}

/* ---------- compare/align 报告（渲染视图；保存仍用原始 Record） ---------- */

export interface AlignItem {
  reqId?: string;
  reqCode?: string;
  reqTitle?: string;
  risk?: string;
  severity?: string;
  codeEvidence?: string;
  impactSummary?: string;
  testFocus?: string;
  reason?: string;
  action?: string;
  requirementChange?: string;
  codeChange?: string;
  impact?: string;
  testAdvice?: string;
  title?: string;
  description?: string;
  acceptanceCriteria: unknown[];
  priority?: string;
  moduleName?: string;
  adoptedReqId?: string;
  adoptedReqCode?: string;
  archived: boolean;
}

export interface AlignReportView {
  mode: string;
  summary: string;
  coverageRate: number | string;
  impactedRequirements: AlignItem[];
  addedByCode: AlignItem[];
  removedByCode: AlignItem[];
  matched: AlignItem[];
  missingInCode: AlignItem[];
  extraInCode: AlignItem[];
  truncatedRepaired: boolean;
  baselineTruncated: boolean;
  changesetTruncated: boolean;
  docTruncated: boolean;
  truncatedLists: boolean;
}

export interface AlignRecordView {
  mode: string;
  documentId: string;
  fromVersionId: string;
  toVersionId: string;
  baseProjectVersionId: string;
  targetProjectVersionId: string;
  report: AlignReportView | null;
  model: string;
  updatedAt: string;
}

/* ---------- 归一化工具 ---------- */

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asList(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function asStr(value: unknown): string {
  return typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
}

function asNumOr0(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) ? n : 0;
}

const asUniRow = (raw: unknown): DiffUnifiedRow => {
  const o = asRecord(raw) ?? {};
  return { kind: asStr(o.kind), oldLineNo: o.oldLineNo, newLineNo: o.newLineNo, text: o.text };
};

const asSideRow = (raw: unknown): DiffSideRow => {
  const o = asRecord(raw) ?? {};
  return {
    kind: asStr(o.kind),
    leftLineNo: o.leftLineNo,
    leftText: o.leftText,
    rightLineNo: o.rightLineNo,
    rightText: o.rightText,
  };
};

export function asDocDiff(raw: unknown): DocDiffData | null {
  const o = asRecord(raw);
  if (!o) return null;
  const sc = asRecord(o.sectionChanges) ?? {};
  const titles = (v: unknown): string[] => asList(v).map(asStr).filter(Boolean);
  return {
    addedLines: asNumOr0(o.addedLines),
    removedLines: asNumOr0(o.removedLines),
    changeKind: asStr(o.changeKind),
    changeRatio:
      typeof o.changeRatio === 'number' || typeof o.changeRatio === 'string' ? o.changeRatio : 0,
    sectionChanges: {
      added: titles(sc.added),
      modified: titles(sc.modified),
      removed: titles(sc.removed),
    },
    unified: asList(o.unified).map(asUniRow),
    sideBySide: asList(o.sideBySide).map(asSideRow),
  };
}

export function asChangeset(raw: unknown): ChangesetData | null {
  const o = asRecord(raw);
  if (!o) return null;
  const s = asRecord(o.summary);
  return {
    status: asStr(o.status),
    truncated: o.truncated === true,
    summary: s
      ? { commits: asNumOr0(s.commits), files: asNumOr0(s.files), contributors: asNumOr0(s.contributors) }
      : null,
    commits: asList(o.commits).map((item) => {
      const r = asRecord(item) ?? {};
      return {
        sha: asStr(r.sha),
        summary: asStr(r.summary),
        repoId: asStr(r.repoId) || undefined,
        repoName: asStr(r.repoName) || undefined,
        commitTime:
          typeof r.commitTime === 'number' || typeof r.commitTime === 'string' ? r.commitTime : null,
        parents: asList(r.parents),
      };
    }),
    files: asList(o.files).map((item) => {
      const r = asRecord(item) ?? {};
      return {
        path: asStr(r.path),
        status: asStr(r.status),
        repoId: asStr(r.repoId) || undefined,
        repoName: asStr(r.repoName) || undefined,
      };
    }),
    failed: asList(o.failed).map((item) => {
      const r = asRecord(item) ?? {};
      const e = asRecord(r.error) ?? {};
      return { repoName: asStr(r.repoName), errorMessage: asStr(e.message) };
    }),
  };
}

export function asChangeDoc(raw: unknown): ChangeDocData | null {
  const o = asRecord(raw);
  if (!o) return null;
  const doc = asRecord(o.doc);
  return doc ? { doc: { content: asStr(doc.content), model: asStr(doc.model) } } : { doc: null };
}

const asAlignItem = (raw: unknown): AlignItem => {
  const o = asRecord(raw) ?? {};
  const pick = (key: string): string | undefined => {
    const v = o[key];
    return typeof v === 'string' ? v : undefined;
  };
  return {
    reqId: pick('reqId'),
    reqCode: pick('reqCode'),
    reqTitle: pick('reqTitle'),
    risk: pick('risk'),
    severity: pick('severity'),
    codeEvidence: pick('codeEvidence'),
    impactSummary: pick('impactSummary'),
    testFocus: pick('testFocus'),
    reason: pick('reason'),
    action: pick('action'),
    requirementChange: pick('requirementChange'),
    codeChange: pick('codeChange'),
    impact: pick('impact'),
    testAdvice: pick('testAdvice'),
    title: pick('title'),
    description: pick('description'),
    acceptanceCriteria: asList(o.acceptanceCriteria),
    priority: pick('priority'),
    moduleName: pick('moduleName'),
    adoptedReqId: pick('adoptedReqId'),
    adoptedReqCode: pick('adoptedReqCode'),
    archived: o.archived === true,
  };
};

export function asAlignReport(raw: unknown): AlignReportView | null {
  const o = asRecord(raw);
  if (!o) return null;
  const items = (v: unknown): AlignItem[] => asList(v).map(asAlignItem);
  return {
    mode: asStr(o.mode),
    summary: asStr(o.summary),
    coverageRate:
      typeof o.coverageRate === 'number' || typeof o.coverageRate === 'string' ? o.coverageRate : 0,
    impactedRequirements: items(o.impactedRequirements),
    addedByCode: items(o.addedByCode),
    removedByCode: items(o.removedByCode),
    matched: items(o.matched),
    missingInCode: items(o.missingInCode),
    extraInCode: items(o.extraInCode),
    truncatedRepaired: o.truncatedRepaired === true,
    baselineTruncated: o.baselineTruncated === true,
    changesetTruncated: o.changesetTruncated === true,
    docTruncated: o.docTruncated === true,
    truncatedLists: o.truncatedLists === true,
  };
}

export function asAlignRecord(raw: unknown): AlignRecordView | null {
  const o = asRecord(raw);
  if (!o) return null;
  return {
    mode: asStr(o.mode),
    documentId: asStr(o.documentId),
    fromVersionId: asStr(o.fromVersionId),
    toVersionId: asStr(o.toVersionId),
    baseProjectVersionId: asStr(o.baseProjectVersionId),
    targetProjectVersionId: asStr(o.targetProjectVersionId),
    report: asAlignReport(o.report),
    model: asStr(o.model),
    updatedAt: asStr(o.updatedAt),
  };
}

/* ---------- 文档修订版本 ---------- */

/** 文档修订下拉用的轻量视图（versionLabel 缺失时回退 version / id）。 */
export function versionLabelOf(v: RequirementDocVersion): string {
  return v.versionLabel || v.version || v.id;
}
