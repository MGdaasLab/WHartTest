import type { DocReview, RequirementModule } from '../../../../types';
import dedupeView from '../../utils/dedupeView';
import reviewSort from '../../utils/reviewSort';

/**
 * Pure helpers for the document-review view: loose record accessors, checklist / dimension
 * matching (same rules as the legacy controller) and the deduped + sorted issue list view.
 * No React and no side effects here.
 */

export interface DimRow {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  isDefault: boolean;
}

export type CheckRow = Record<string, unknown>;
export type IssueRow = Record<string, unknown>;

export function strVal(value: unknown): string {
  return value === undefined || value === null ? '' : String(value);
}

export function numVal(value: unknown): number | null {
  if (value === undefined || value === null || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Read a label out of a fixed-key copy map (severity / result / conclusion …); falls back to the key. */
export function copyLabel(map: unknown, key: string): string {
  const rec = asRecord(map);
  return rec ? strVal(rec[key]) || key : key;
}

export function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

export function normalizeDim(raw: unknown): DimRow | null {
  const rec = asRecord(raw);
  if (!rec) return null;
  const id = strVal(rec.id).trim();
  if (!id) return null;
  return {
    id,
    name: strVal(rec.name),
    description: strVal(rec.description),
    enabled: typeof rec.enabled === 'boolean' ? rec.enabled : true,
    isDefault: rec.isDefault === true,
  };
}

export function normalizeDimList(raw: unknown): DimRow[] {
  const list = Array.isArray(raw) ? raw : [];
  return list.map(normalizeDim).filter((d): d is DimRow => Boolean(d));
}

export type ScoreGrade = 'excellent' | 'good' | 'fair' | 'poor';

export function scoreGrade(score: number): ScoreGrade {
  if (score >= 85) return 'excellent';
  if (score >= 70) return 'good';
  if (score >= 55) return 'fair';
  return 'poor';
}

/** Antd status presets for the score grade tags. */
export const GRADE_TAG_COLOR: Record<ScoreGrade, 'success' | 'processing' | 'warning' | 'error'> = {
  excellent: 'success',
  good: 'processing',
  fair: 'warning',
  poor: 'error',
};

/** Antd standard status palette for the score bars (not brand colors). */
export const GRADE_BAR_COLOR: Record<ScoreGrade, string> = {
  excellent: '#52c41a',
  good: '#1677ff',
  fair: '#faad14',
  poor: '#ff4d4f',
};

export function isChecklistItemFailed(check: unknown): boolean {
  const rec = asRecord(check);
  if (!rec) return false;
  if (rec.failed === true) return true;
  const note = strVal(rec.note);
  return note.includes('审核未完成') || note.includes('AI review failed');
}

export function checklistOf(review: DocReview | null | undefined): CheckRow[] {
  const rec = asRecord(review);
  const raw = rec ? rec.checklist : null;
  if (!Array.isArray(raw)) return [];
  return raw.filter((c) => asRecord(c) !== null);
}

export function findDimensionForCheck(check: unknown, dims: DimRow[]): DimRow | null {
  const rec = asRecord(check);
  if (!rec || !dims.length) return null;
  const cid = strVal(rec.dimensionId).trim();
  if (cid) {
    const byId = dims.find((d) => d.id === cid);
    if (byId) return byId;
  }
  const cname = strVal(rec.item).trim().toLowerCase();
  if (!cname) return null;
  return dims.find((d) => d.name.trim().toLowerCase() === cname) || null;
}

export function findCheckForDim(dim: DimRow, checklist: CheckRow[]): CheckRow | null {
  const hit = checklist.find((c) => {
    const rec = asRecord(c);
    if (!rec) return false;
    const cid = strVal(rec.dimensionId).trim();
    if (cid && cid === dim.id) return true;
    return strVal(rec.item).trim().toLowerCase() === dim.name.trim().toLowerCase();
  });
  return hit || null;
}

export interface FailedReviewInfo {
  failedChecks: CheckRow[];
  failedDims: DimRow[];
}

export function getFailedReviewDimensions(
  review: DocReview | null | undefined,
  dims: DimRow[],
): FailedReviewInfo {
  const checklist = checklistOf(review);
  const failedChecks = checklist.filter((c) => isChecklistItemFailed(c));
  const failedDims: DimRow[] = [];
  const seen = new Set<string>();
  for (const c of failedChecks) {
    const matched = findDimensionForCheck(c, dims);
    if (matched && !seen.has(matched.id)) {
      seen.add(matched.id);
      failedDims.push(matched);
    }
  }
  return { failedChecks, failedDims };
}

export interface DocReviewData {
  document: Record<string, unknown> | null;
  review: DocReview | null;
  issues: IssueRow[];
  failedDimensions: Array<{ id?: string; name?: string; error?: string }>;
  truncatedRepaired: boolean;
}

export function normalizeDocReviewData(raw: unknown): DocReviewData {
  const rec = asRecord(raw) || {};
  const issues = Array.isArray(rec.issues) ? rec.issues : [];
  const failed = Array.isArray(rec.failedDimensions) ? rec.failedDimensions : [];
  return {
    document: asRecord(rec.document),
    review: asRecord(rec.review) ? (rec.review as DocReview) : null,
    issues: issues.filter((i) => asRecord(i) !== null),
    failedDimensions: failed.map((f) => {
      const fr = asRecord(f);
      return { id: strVal(fr?.id), name: strVal(fr?.name), error: strVal(fr?.error) };
    }),
    truncatedRepaired: rec.truncatedRepaired === true,
  };
}

interface DedupeViewResult {
  issues: IssueRow[];
  mergedTotal: number;
}

/**
 * Issues as displayed in the report: dedupe view first (main entries kept, sources hidden,
 * same rules as the worker side) then sorted by severity > module order (WHTEST-1440).
 */
export function buildIssueRows(
  data: DocReviewData | null,
  modules: RequirementModule[] | undefined,
): IssueRow[] {
  if (!data) return [];
  const view = dedupeView.buildDedupeIssueView({
    issues: data.issues,
    review: data.review,
  }) as unknown as DedupeViewResult;
  const moduleNames = (Array.isArray(modules) ? modules : []).map((m) => strVal(m && m.name));
  return reviewSort.sortReviewIssues(view.issues, moduleNames) as unknown as IssueRow[];
}

/** UTF-8 text → standard base64 for the bridge download (host accepts contentBase64). */
export function textToBase64(text: string): string {
  const bytes = new TextEncoder().encode(text);
  const parts: string[] = [];
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    parts.push(String.fromCharCode(...Array.from(bytes.subarray(i, i + step))));
  }
  return window.btoa(parts.join(''));
}