import type { Requirement, RequirementDocument } from '../../../types';

export function escapeHtml(val: unknown): string {
  return String(val === null || val === undefined ? '' : val)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function formatSize(bytes: unknown): string {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

/** 时间存的是 ISO 8601 UTC；没有时区标记的按 UTC 补上，再换成浏览器的本地时间显示。 */
export function formatTime(iso: unknown): string {
  if (!iso) return '-';
  const raw = String(iso);
  const normalized = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(raw)
    ? `${raw}Z`
    : raw;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return raw.length >= 16 ? raw.slice(5, 16).replace('T', ' ') : raw;
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const DOC_STATUS_ALIAS: Record<string, string> = { pending_confirm: 'approved', rejected: 'approved' };

export function displayDocStatus(status: unknown): string {
  const raw = String(status || 'unreviewed');
  return DOC_STATUS_ALIAS[raw] || raw;
}

export function isDocReviewed(status: unknown): boolean {
  return displayDocStatus(status) === 'approved';
}

export function docReviewRate(docs: RequirementDocument[]): number {
  if (!docs.length) return 0;
  const reviewed = docs.filter((d) => isDocReviewed(d.reviewStatus)).length;
  return Math.round((reviewed * 100) / docs.length);
}

export function normalizePriority(value: unknown): 'P0' | 'P1' | 'P2' {
  return value === 'P0' || value === 'P2' ? value : 'P1';
}

export function effectiveProjectVersionId(scope: 'current' | 'all', versionId: string): string {
  return scope === 'current' && versionId ? versionId : '';
}

/** 文档是否关联给定项目版本：主字段或任一修订版（versionsSummary）关联都算（J1dwnddM8RmhKzFL）。 */
export function docMatchesProjectVersion(doc: RequirementDocument, versionId: string): boolean {
  if (String(doc.projectVersionId || '') === versionId) return true;
  return (doc.versionsSummary || []).some((v) => String(v.projectVersionId || '') === versionId);
}

/**
 * WHTEST-1418：顶栏版本范围收口到文档口径——只看选中版本时只保留关联该版本的文档
 * （未关联版本 / 关联其他版本的不出现；切回「全部版本」恢复全量）。
 */
export function versionScopedDocs(
  docs: RequirementDocument[],
  scopePref: 'current' | 'all',
  versionId: string,
): RequirementDocument[] {
  return scopePref !== 'all' && versionId
    ? docs.filter((d) => docMatchesProjectVersion(d, versionId))
    : docs;
}

export function requirementStatusKey(req: Requirement): string {
  return String(req.status || 'pending');
}

export function compareByUpdatedDesc(a: { updatedAt?: string }, b: { updatedAt?: string }): number {
  return String(b.updatedAt || '').localeCompare(String(a.updatedAt || ''));
}
