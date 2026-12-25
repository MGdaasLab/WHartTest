/** Formatting helpers, ported line-by-line from the vanilla `ui/core.js`. */

/** Numbers become non-negative integer strings; anything else is "0". */
export function num(value: unknown): string {
  const n = Number(value);
  return Number.isFinite(n) ? String(Math.max(0, Math.trunc(n))) : '0';
}

/** Ratios normalize to 0-100 integers: fractional values ≤1 are read as 0-1 shares. */
export function ratePct(value: unknown): number | null {
  const n = Number(value);
  if (!Number.isFinite(n)) return null;
  if (n > 0 && n <= 1 && !Number.isInteger(n)) return Math.round(n * 100);
  return Math.round(Math.min(100, Math.max(0, n)));
}

/**
 * Times are stored as ISO 8601 UTC; a value without a timezone marker is read as UTC, then
 * shown in the browser's local time.
 */
export function formatTime(iso: unknown, withSeconds = false): string {
  if (!iso) return '—';
  const raw = String(iso);
  const normalized = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(raw) ? `${raw}Z` : raw;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return raw;
  const p = (n: number) => String(n).padStart(2, '0');
  const out = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return withSeconds ? `${out}:${p(d.getSeconds())}` : out;
}

export function formatDuration(ms: unknown): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n < 0) return '—';
  if (n < 1000) return `${Math.round(n)} ms`;
  if (n < 60000) return `${(n / 1000).toFixed(n < 10000 ? 2 : 1)} s`;
  const m = Math.floor(n / 60000);
  const s = Math.round((n % 60000) / 1000);
  return `${m} m ${String(s).padStart(2, '0')} s`;
}

export function formatSize(bytes: unknown): string {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

export function truncate(text: unknown, max: number): string {
  const s = text === null || text === undefined ? '' : String(text);
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

/** Row ids for editor tables: stable enough as React keys within one editing session. */
let uidCounter = 0;
export function uid(prefix: string): string {
  uidCounter += 1;
  return `${prefix}-${Date.now().toString(36)}${uidCounter.toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

export function parseJson(text: unknown): unknown {
  if (typeof text !== 'string' || !text.trim()) return undefined;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return undefined;
  }
}
