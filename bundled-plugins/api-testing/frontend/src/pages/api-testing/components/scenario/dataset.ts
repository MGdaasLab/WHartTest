/** Normalize a scenario CSV dataset returned by the worker into the page's typed shape. */
import type { ScenarioDataset } from '../../../../types';

const str = (value: unknown): string => (value === null || value === undefined ? '' : String(value));

export function normalizeScenarioDataset(raw: unknown): ScenarioDataset | null {
  if (!raw || typeof raw !== 'object') return null;
  const src = raw as Record<string, unknown>;
  if (!Array.isArray(src.columns) || !Array.isArray(src.rows)) return null;
  const columns = src.columns.map((column) => str(column).trim());
  if (!columns.length || columns.some((column) => !column)) return null;
  const rows = src.rows
    .filter((row): row is unknown[] => Array.isArray(row))
    .map((row) => row.map((cell) => str(cell)));
  if (!rows.length || rows.some((row) => row.length !== columns.length)) return null;
  return {
    filename: str(src.filename).trim() || 'dataset.csv',
    columns,
    rows,
  };
}
