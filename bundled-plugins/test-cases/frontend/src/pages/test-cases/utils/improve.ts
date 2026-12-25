import type { TestCase } from '../../../types';

/** The applied count is display-only; the worker is the authority on which fields landed. */
export function countAppliedChanges(next: TestCase, before: TestCase | null): number {
  if (!before) return 1;
  const fields: (keyof TestCase)[] = ['title', 'priority', 'preconditions', 'steps', 'remark'];
  return fields.filter((field) => JSON.stringify(next[field]) !== JSON.stringify(before[field])).length || 1;
}
