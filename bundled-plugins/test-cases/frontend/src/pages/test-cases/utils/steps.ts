import type { CaseStep } from '../../../types';

function text(value: unknown): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number') return String(value);
  return '';
}

/** Normalize one step from the API (`expected`) or a lenient legacy/AI payload (`expect`). */
export function toCaseStep(raw: unknown): CaseStep {
  const item = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  return {
    action: text(item.action),
    expected: text(item.expected ?? item.expect),
  };
}

/** Normalize a steps array; drops entries that are blank on both sides. */
export function toCaseSteps(raw: unknown): CaseStep[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .map(toCaseStep)
    .filter((step) => step.action.trim() || step.expected.trim());
}
