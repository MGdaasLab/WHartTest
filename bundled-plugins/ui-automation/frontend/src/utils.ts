import type { HostVersion } from './types';

export function str(value: unknown): string {
  return value === null || value === undefined ? '' : String(value);
}

/** 非负整数展示（旧 core.js num：非法 / 负数一律回落 0）。 */
export function num(value: unknown): string {
  const n = Number(value);
  return Number.isFinite(n) ? String(Math.max(0, Math.trunc(n))) : '0';
}

/** ISO 时间 → 本地 `YYYY-MM-DD HH:mm`；空值显示破折号，非法串截前 16 字符。 */
export function formatTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return str(iso).slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 执行耗时统一按秒展示（保留一位小数，17547ms → 17.5）；底层仍用毫秒。 */
export function formatDurationSec(ms: unknown): string {
  const n = Number(ms);
  if (!Number.isFinite(n) || n <= 0) return '0.0';
  return (n / 1000).toFixed(1);
}

export interface VersionNameSource {
  versionId?: string;
  versionName?: string;
  versions?: HostVersion[];
  versionNames?: Record<string, string>;
}

/** 按版本 id 解析展示名：当前选中版本优先用宿主给的 versionName，其余查版本表。 */
export function versionNameOf(id: string, source: VersionNameSource): string {
  if (!id) return '';
  if (id === source.versionId && source.versionName) return source.versionName;
  const fromMap = source.versionNames?.[id];
  if (fromMap) return fromMap;
  const hit = (source.versions || []).find((v) => v && v.id === id);
  return hit ? str(hit.name || id) : id;
}

/** 执行 / 步骤状态 → antd Tag 语义色。 */
export function statusTagColor(status: string): 'success' | 'warning' | 'error' | 'default' {
  const tone = statusTone(status);
  return tone === 'success' ? 'success'
    : tone === 'warning' ? 'warning'
    : tone === 'danger' ? 'error'
    : 'default';
}

/** 执行 / 步骤状态 → 全局状态标签类（unknown / muted 归到 default）。 */
export function statusTagClassName(status: string): string {
  const tone = statusTone(status);
  return `status status--${tone === 'muted' ? 'default' : tone}`;
}

export function statusTone(status: string): 'success' | 'warning' | 'danger' | 'muted' {
  if (status === 'passed' || status === 'done' || status === 'approved') return 'success';
  if (status === 'queued' || status === 'running' || status === 'pending') return 'warning';
  if (status === 'failed' || status === 'error' || status === 'cancelled' || status === 'rejected') return 'danger';
  return 'muted';
}
