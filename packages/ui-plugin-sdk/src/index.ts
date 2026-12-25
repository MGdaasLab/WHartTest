export const SLOTS = {
  'nav.item':               { v: 1, many: true },
  'page.route':             { v: 1, many: true },
  'page.tab':               { v: 1, many: true },
  'dashboard.card':         { v: 1, many: true },
  'table.column':           { v: 1, many: true },
  'requirement.detail.tab': { v: 1, many: true },
  'case.detail.tab':        { v: 1, many: true },
  'defect.detail.tab':      { v: 1, many: true },
  'execution.detail.tab':   { v: 1, many: true },
  'report.view':            { v: 1, many: true },
  'settings.section':       { v: 1, many: true },
  'chat.composer.status':   { v: 1, many: true },
  'chat.composer.action':   { v: 1, many: true },
  'quickchat.action':       { v: 1, many: true },
  'tool.call.toolview':     { v: 1, many: true },
  // Project-layer slots (additive v1)
  'project.nav.item':       { v: 1, many: true },
  'project.page.route':     { v: 1, many: true },
  'project.page.tab':       { v: 1, many: true },
  'project.config.section': { v: 1, many: true },
  // Auth / login slots (additive v1; reserved for external SSO plugins)
  'login.provider':         { v: 1, many: true },
} as const;

export type SlotId = keyof typeof SLOTS;

export interface SlotItem {
  id: string;
  label?: string;
  order: number;
  contract: string;
  path?: string;
  data?: Record<string, unknown>;
}

export interface CompositionResponse {
  schemaVersion: 1;
  etag: string;
  generatedAt: string;
  expiresAt: string;
  user: { id: string; displayName: string };
  tenant: { id: string; name: string };
  project: { id: string; name: string };
  menu: Array<{ id: string; label: string; path: string; order: number }>;
  routes: Array<{ path: string; page: string; contract: string }>;
  slots: Partial<Record<SlotId, SlotItem[]>>;
  uiCapabilities: string[];
}

export interface PluginManifest {
  manifestVersion: 1;
  id: string;
  name: string;
  version: string;
  apiVersion: string;
  kind: 'core' | 'module' | 'integration' | 'executor' | 'ai' | 'ui';
  tier: 'T0' | 'T1' | 'T2';
  distribution?: 'binary' | 'source';
  provides?: string[];
  permissions?: string[];
  capabilities?: string[];
  license?: { free?: boolean; sku?: string; features?: string[]; editions?: string[] };
  data?: { class: 'primary' | 'auxiliary' | 'none'; schema?: string; retention?: 'keep' | 'export' | 'purge' };
  client?: {
    runtime: 'bundled' | 'bundle' | 'iframe';
    entry: string;
    sdk: string;
    scope?: 'platform' | 'project';
    placement?: {
      mode: 'standalone' | 'group';
      groupKey?: string;
      label?: string;
      icon?: string;
      order?: number;
    };
    apiAllowlist?: string[];
  };
  apiAllowlist?: string[];
}

export interface Disposable {
  dispose(): void;
}

export interface Contribution<S extends SlotId = SlotId> {
  slot: S;
  id: string;
  order?: number;
  label: string;
  permission?: string;
  contract: `${S}@1`;
  data?: unknown;
  load?: () => Promise<{ default: unknown }>;
  meta?: Record<string, unknown>;
}

export interface PluginContext {
  readonly manifest: Readonly<PluginManifest>;
  readonly slots: { add<S extends SlotId>(c: Contribution<S>): Disposable };
  readonly ui: {
    /** Reads precomputed server uiCapabilities only; never evaluates roles or licenses locally (CONTRACTS-v1 C1). */
    can(flag: string): boolean;
  };
  readonly toast: (msg: string, level?: 'info' | 'success' | 'warn' | 'error') => void;
  readonly navigate: (to: string) => void;
  readonly log: (level: 'debug' | 'info' | 'warn' | 'error', msg: string, data?: unknown) => void;
  readonly effect: (fn: () => void | (() => void)) => void;
}

export interface UIPluginDefinition {
  manifest: PluginManifest;
  setup(ctx: PluginContext): void | Promise<void>;
}

export function definePlugin(definition: UIPluginDefinition): UIPluginDefinition {
  return definition;
}

export * from './iframe-bridge';
