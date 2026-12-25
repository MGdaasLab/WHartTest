/*
 * Per-user page preferences stored in the plugin's own KV (host plugin.store.get/put).
 *
 * The T2 sandbox iframe has an opaque origin and cannot read localStorage, so preferences go
 * through the bridge (host isolates them per logged-in user; keys are scoped per project).
 * If storage fails (read-only project, old host without allowlist), fall back to this page
 * session's memory without breaking any feature.
 */
import { getBridge, getProjectId } from './api';

const NAMESPACE = 'prefs';
const memory = new Map<string, Record<string, unknown>>();
const cache = new Map<string, Record<string, unknown>>();
let hydrated: { key: string; promise: Promise<Record<string, unknown>> } | null = null;

function storageKey(): string {
  return 'run.' + getProjectId();
}

/** Read the stored preferences once per project; values written in this session win on merge. */
async function hydrate(key: string): Promise<Record<string, unknown>> {
  let saved: Record<string, unknown> = {};
  try {
    const res = await getBridge().rpc<{ found?: boolean; value?: unknown }>(
      'plugin.store.get',
      { namespace: NAMESPACE, key },
      15000,
    );
    const value = res && res.found && res.value;
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      saved = value as Record<string, unknown>;
    }
  } catch {
    /* read-only project / old host: session memory only */
  }
  const merged = { ...saved, ...(memory.get(key) || {}) };
  cache.set(key, merged);
  return merged;
}

/** Wait for the current project's preferences before deciding defaults; re-hydrates after project changes. */
export function ready(): Promise<Record<string, unknown>> {
  const key = storageKey();
  if (!hydrated || hydrated.key !== key) {
    hydrated = { key, promise: hydrate(key).catch(() => ({})) };
  }
  return hydrated.promise;
}

export function get(name: string): unknown {
  return (cache.get(storageKey()) || {})[name];
}

export function set(name: string, value: unknown): void {
  const key = storageKey();
  const next = { ...(cache.get(key) || memory.get(key) || {}), [name]: value };
  cache.set(key, next);
  memory.set(key, next);
  try {
    void getBridge()
      .rpc('plugin.store.put', { namespace: NAMESPACE, key, value: next }, 15000)
      .catch(() => {
        /* write failed: keep it in session memory only */
      });
  } catch {
    /* bridge unavailable: session memory only */
  }
}
