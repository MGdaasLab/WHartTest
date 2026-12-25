/**
 * Status badges and the linked-case change mark. Class names keep the `at-*` convention
 * (styles/api-testing.css owns the tokens) so both the domain pills and the change mark
 * stay consistent across tabs, tables and the API tree.
 */
import React from 'react';
import { Tooltip } from 'antd';
import { CircleAlert, CircleX } from 'lucide-react';
import { PRIORITIES, PILL_KINDS } from '../constants';
import { useHost } from '../hooks/useHost';
import { getCopy } from '../i18n';
import { formatTime } from '../utils/format';
import { AppIcon } from './icon/AppIcon';
import type { CaseChange, Language, LinkedTestCase } from '../types';

export function Pill({ kind, label, small }: { kind: string; label: React.ReactNode; small?: boolean }) {
  const cls = PILL_KINDS.has(kind) ? kind : 'neutral';
  return <span className={`at-pill${small ? ' at-pill--sm' : ''} at-pill--${cls}`}>{label}</span>;
}

export function MethodBadge({ method }: { method: string }) {
  const m = String(method || '').toUpperCase();
  const kind = /^[A-Z]+$/.test(m) ? m.toLowerCase() : 'other';
  return <span className={`at-method at-method--${kind}`}>{m || '—'}</span>;
}

export function PriorityBadge({ priority }: { priority: string }) {
  const p = (PRIORITIES as readonly string[]).includes(priority) ? priority : 'P1';
  return <span className={`at-prio at-prio--${p}`}>{p}</span>;
}

/** API lifecycle badge: pending (orange) / tested (green); unknown values read as pending. */
export function ApiStatusPill({ status }: { status: string }) {
  const { lang } = useHost();
  const t = getCopy(lang);
  const s = status === 'tested' ? 'tested' : 'pending';
  return (
    <span className={`at-pill at-pill--sm at-pill--${s === 'tested' ? 'done' : 'pending'}`} data-api-status={s}>
      {t.apiStatusLabels[s] || s}
    </span>
  );
}

export function caseChangeOf(testCase: unknown): CaseChange | null {
  const change =
    testCase && typeof testCase === 'object'
      ? (testCase as { change?: unknown }).change
      : null;
  return change && typeof change === 'object' && ['deleted', 'changed'].includes((change as CaseChange).state)
    ? (change as CaseChange)
    : null;
}

/** Extra class for the linked-name span: color and the deleted strikethrough come from CSS. */
export function caseRefClass(testCase: LinkedTestCase | null | undefined, base = ''): string {
  const change = caseChangeOf(testCase);
  if (!change) return base;
  return `${base} at-case-ref is-${change.state}`.trim();
}

/** Tooltip text of the mark; noun is this record's noun ("场景用例" / "接口用例"). */
export function caseChangeText(change: CaseChange, noun: string, lang: Language): string {
  const t = getCopy(lang);
  const when = change.at ? formatTime(change.at, true) : '';
  const stamp = when || change.by ? t.caseChangeStamp(when, String(change.by || '')) : '';
  if (change.state === 'deleted') return t.caseDeletedTip(noun, stamp);
  const labels = t.caseChangeFields;
  const fields = (Array.isArray(change.fields) ? change.fields : [])
    .map((field) => (Object.prototype.hasOwnProperty.call(labels, field) ? labels[field] : ''))
    .filter(Boolean);
  return t.caseChangedTip(fields, stamp);
}

/** The mark itself: icon + accessible name; the tooltip explains who / when / what moved. */
export function CaseChangeMark({ change, noun }: { change: CaseChange | null; noun: string }) {
  const { lang } = useHost();
  const t = getCopy(lang);
  if (!change) return null;
  const kind = change.state === 'deleted' ? 'deleted' : 'changed';
  const label = kind === 'deleted' ? t.caseDeletedShort : t.caseChangedShort;
  return (
    <Tooltip title={caseChangeText(change, noun, lang)} mouseEnterDelay={0.12}>
      <span className={`at-case-mark at-case-mark--${kind}`} tabIndex={0} role="img" aria-label={label}>
        <AppIcon icon={kind === 'deleted' ? CircleX : CircleAlert} size={12} />
      </span>
    </Tooltip>
  );
}
