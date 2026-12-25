/*
 * Project environments = where the system under test lives (address + variables).
 *
 * Environments are maintained only in the host's Project Config > Environments. The page reads
 * options from host.project.environments (id / name / baseUrl / isDefault), read-only, and passes
 * the chosen environmentId to the host for execution.
 *
 * Legacy compatibility (pure logic, no DOM/bridge dependency):
 * - the plugin's old environment records are never read/written again, only their names and
 *   addresses are read once for a one-time migration notice;
 * - old environments map onto project environments by name (case-insensitive), then by address;
 * - an unmatched legacy environment is marked missing and points at Project Config > Environments;
 *   never guess or fall back to another environment.
 */
import type {
  EnvironmentOption,
  LegacyEnvironment,
  MissingEnvironment,
} from './types';

export interface LegacyMatch {
  name: string;
  baseUrl: string;
  match: EnvironmentOption | null;
}

export type EnvironmentPickReason =
  | 'remembered'
  | 'legacy-name'
  | 'legacy-url'
  | 'missing'
  | 'none'
  | 'default'
  | 'first';

export interface PickEnvironmentInput {
  options?: EnvironmentOption[] | null;
  legacy?: LegacyEnvironment[] | null;
  rememberedId?: string;
}

export interface PickEnvironmentResult {
  selectedId: string;
  reason: EnvironmentPickReason;
  missing: MissingEnvironment | null;
}

export function normName(value: unknown): string {
  return String(value === null || value === undefined ? '' : value).trim().toLowerCase();
}

/** Address normalization: scheme/host are case-insensitive; trailing slashes and fragments drop. */
export function normUrl(value: unknown): string {
  const raw = String(value === null || value === undefined ? '' : value).trim();
  if (!raw) return '';
  try {
    const parsed = new URL(raw);
    return (parsed.origin + parsed.pathname.replace(/\/+$/, '')).toLowerCase();
  } catch {
    return raw.toLowerCase().replace(/\/+$/, '');
  }
}

function optionsOf(options: unknown): EnvironmentOption[] {
  return (Array.isArray(options) ? options : []).filter(
    (env): env is EnvironmentOption => Boolean(env && (env as EnvironmentOption).id),
  );
}

function legacyDefault(legacy: unknown): LegacyEnvironment | null {
  const list = Array.isArray(legacy) ? (legacy as LegacyEnvironment[]) : [];
  return list.find((item) => item && item.isDefault) || list[0] || null;
}

/** Match one legacy environment: name first (case-insensitive), then address; otherwise null. */
export function matchLegacyItem(
  item: LegacyEnvironment | null | undefined,
  options: EnvironmentOption[] | null | undefined,
): EnvironmentOption | null {
  if (!item) return null;
  const list = optionsOf(options);
  const byName = list.find((env) => normName(env.name) === normName(item.name));
  if (byName) return byName;
  const url = normUrl(item.baseUrl);
  return url ? list.find((env) => normUrl(env.baseUrl) === url) || null : null;
}

/** Match every legacy environment (for the migration notice). */
export function matchLegacy(
  legacy: LegacyEnvironment[] | null | undefined,
  options: EnvironmentOption[] | null | undefined,
): LegacyMatch[] {
  return (Array.isArray(legacy) ? legacy : []).map((item) => ({
    name: String((item && item.name) || ''),
    baseUrl: String((item && item.baseUrl) || ''),
    match: matchLegacyItem(item, options),
  }));
}

/**
 * Which project environment should be selected.
 *
 * remembered > legacy matched by name/address > (legacy unmatched = missing, select nothing)
 * > project default / first.
 * When the legacy environment is missing we do not pick a substitute: old cases' relative paths
 * would run against the wrong address, which is worse than not running.
 */
export function pickEnvironment({
  options,
  legacy,
  rememberedId,
}: PickEnvironmentInput): PickEnvironmentResult {
  const list = optionsOf(options);
  const remembered = rememberedId ? list.find((env) => env.id === rememberedId) : null;
  if (remembered) return { selectedId: remembered.id, reason: 'remembered', missing: null };
  const old = legacyDefault(legacy);
  if (old) {
    const match = matchLegacyItem(old, options);
    if (match) {
      return {
        selectedId: match.id,
        reason: normName(match.name) === normName(old.name) ? 'legacy-name' : 'legacy-url',
        missing: null,
      };
    }
    return {
      selectedId: '',
      reason: 'missing',
      missing: { name: String(old.name || ''), baseUrl: String(old.baseUrl || '') },
    };
  }
  if (!list.length) return { selectedId: '', reason: 'none', missing: null };
  const preferred = list.find((env) => env.isDefault) || list[0];
  return {
    selectedId: preferred.id,
    reason: preferred.isDefault ? 'default' : 'first',
    missing: null,
  };
}

/** Dropdown label: name + address (name only when there is no address). */
export function optionLabel(env: EnvironmentOption | null | undefined): string {
  const name = String((env && env.name) || (env && env.id) || '');
  const url = String((env && env.baseUrl) || '');
  return url ? name + ' · ' + url : name;
}
