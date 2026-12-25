import { useCallback, useRef, useState } from 'react';
import type { EnvState } from '../app/contracts';
import { getBridge, projectRead } from '../api';
import { pickEnvironment } from '../environment';
import * as prefs from '../prefs';
import type {
  EnvironmentOption,
  LegacyEnvironment,
  MissingEnvironment,
} from '../types';

type EnvLoad =
  | { ok: true; items: EnvironmentOption[] }
  | { ok: false; err: unknown };

function asEnvironments(raw: unknown): EnvironmentOption[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .map((item) => (item && typeof item === 'object' ? (item as EnvironmentOption) : null))
    .filter((item): item is EnvironmentOption => Boolean(item && item.id));
}

function asLegacyEnvironments(raw: unknown): LegacyEnvironment[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((item): item is LegacyEnvironment => Boolean(item && typeof item === 'object'));
}

export function useEnvironment(): EnvState {
  const [envs, setEnvs] = useState<EnvironmentOption[]>([]);
  const [envId, setEnvId] = useState('');
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [missing, setMissing] = useState<MissingEnvironment | null>(null);
  const [legacy, setLegacy] = useState<LegacyEnvironment[]>([]);
  const [migrationDismissed, setMigrationDismissed] = useState(false);
  const seq = useRef(0);
  const envsRef = useRef<EnvironmentOption[]>([]);
  const envIdRef = useRef('');

  const applyEnvs = useCallback((next: EnvironmentOption[]) => {
    envsRef.current = next;
    setEnvs(next);
  }, []);

  /** Load project environment options + legacy names/addresses, then settle the selection. */
  const reload = useCallback(async () => {
    const my = ++seq.current;
    const [envRes, legacyItems] = await Promise.all([
      getBridge()
        .rpc<{ items?: unknown }>('host.project.environments', {}, 15000)
        .then((res): EnvLoad => ({ ok: true, items: asEnvironments(res && res.items) }))
        .catch((err: unknown): EnvLoad => ({ ok: false, err })),
      projectRead<{ items?: unknown }>('migration/legacy-environments')
        .then((res) => asLegacyEnvironments(res && res.items))
        .catch((): LegacyEnvironment[] => []),
    ]);
    if (my !== seq.current) return;
    let nextEnvs = envsRef.current;
    if (envRes.ok) {
      nextEnvs = envRes.items;
      applyEnvs(nextEnvs);
      setError(null);
    } else {
      // Keep the previous list when the read fails; the guide notice explains the failure.
      setError(envRes.err);
    }
    setLegacy(legacyItems);
    setLoaded(true);
    await prefs.ready();
    if (my !== seq.current) return;
    setMigrationDismissed(prefs.get('envNoticeDismissed') === '1');
    const remembered = envIdRef.current || String(prefs.get('envId') || '');
    const result = pickEnvironment({
      options: nextEnvs,
      legacy: legacyItems,
      rememberedId: remembered,
    });
    envIdRef.current = result.selectedId;
    setEnvId(result.selectedId);
    setMissing(result.missing);
  }, [applyEnvs]);

  const selectEnv = useCallback((id: string) => {
    const next = String(id || '');
    envIdRef.current = next;
    setEnvId(next);
    if (next) setMissing(null);
    prefs.set('envId', next);
  }, []);

  const dismissMigration = useCallback(() => {
    prefs.set('envNoticeDismissed', '1');
    setMigrationDismissed(true);
  }, []);

  const currentId = envs.some((env) => env.id === envId) ? envId : '';

  return {
    envs,
    envId,
    currentId,
    loaded,
    error,
    missing,
    legacy,
    migrationDismissed,
    selectEnv,
    reload,
    dismissMigration,
  };
}
