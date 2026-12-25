import React, { createContext, useContext, useEffect, useState, useCallback, useMemo } from 'react';
import type { Language } from '../types';
import { getBridge, updateScope } from '../api';
import { getCopy, type Copy } from '../i18n';

export interface HostVersion {
  id: string;
  name: string;
  status?: string;
}

interface HostCtx {
  ready: boolean;
  lang: Language;
  dark: boolean;
  t: Copy;
  surface: 'page' | 'card';
  projectId: string;
  projectName: string;
  versionId: string;
  versionName: string;
  versions: HostVersion[];
  versionNames: Record<string, string>;
  scopePref: 'current' | 'all';
  canWrite: boolean;
  readOnlyReasonKey: string;
  /** Host deep link params (host.navigate query, sanitized strings): e.g. `caseId` / `reqId`. */
  navigation: Record<string, string> | null;
  refresh: () => void;
  /** 订阅宿主的 host.dataChanged 弱通知（本插件消费的需求等源数据变化后触发）：返回退订函数。 */
  onDataChanged: (cb: (payload: Record<string, unknown>) => void) => () => void;
}

type RawContext = Record<string, unknown>;
const Ctx = createContext<HostCtx>(null!);

function asRecord(value: unknown): RawContext | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as RawContext : null;
}

function asText(value: unknown): string {
  return typeof value === 'string' ? value : typeof value === 'number' ? String(value) : '';
}

function normalizeContext(raw: unknown): Partial<HostCtx> | null {
  const source = asRecord(raw);
  if (!source) return null;
  const next: Partial<HostCtx> = {};

  if (source.surface === 'card' || source.surface === 'page') next.surface = source.surface;
  if (source.mode === 'dark' || source.mode === 'light') next.dark = source.mode === 'dark';
  if (source.language === 'zh' || source.language === 'en') next.lang = source.language;
  if (typeof source.canWrite === 'boolean') next.canWrite = source.canWrite;
  if (typeof source.readOnlyReasonKey === 'string') {
    next.readOnlyReasonKey = source.readOnlyReasonKey;
  }

  const project = asRecord(source.project);
  if (project) {
    next.projectId = asText(project.id);
    next.projectName = asText(project.name) || next.projectId;
  } else if (typeof source.projectId === 'string') {
    next.projectId = source.projectId;
    next.projectName = asText(source.projectName) || source.projectId;
  }

  const version = asRecord(source.version);
  const versionId = asText(version?.id) || asText(source.versionId);
  const versions = Array.isArray(source.versions) ? source.versions : [];
  next.versions = versions.map((raw) => asRecord(raw)).filter((item): item is RawContext => Boolean(item))
    .map((item) => ({
      id: asText(item.id),
      name: asText(item.name) || asText(item.id),
      status: asText(item.status),
    }))
    .filter((item) => Boolean(item.id));
  if (versionId) {
    next.versionId = versionId;
    const named = next.versions.find((item) => item.id === versionId);
    next.versionName = asText(version?.name) || named?.name || asText(source.versionName);
  } else {
    next.versionId = '';
    next.versionName = '';
  }

  // Host's versionScope is the top-bar preference: all versions, or only the selected one.
  next.scopePref = source.versionScope === 'all' ? 'all' : 'current';

  const navigation = asRecord(source.navigation);
  if (navigation) next.navigation = navigation as HostCtx['navigation'];

  return next;
}

function readCtx(): Partial<HostCtx> | null {
  try { return normalizeContext(getBridge().getContext()); }
  catch { return null; }
}

function resolveWrite(ctx: Partial<HostCtx> | null): { canWrite: boolean; reasonKey: string } {
  if (!ctx?.versionId) return { canWrite: false, reasonKey: 'version_required' };
  if (ctx.canWrite === false) {
    return { canWrite: false, reasonKey: ctx.readOnlyReasonKey || 'plugin_readonly_in_project' };
  }
  return { canWrite: true, reasonKey: '' };
}

export function HostProvider({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false);
  const [ctx, setCtx] = useState<Partial<HostCtx> | null>(null);
  const [dark, setDark] = useState(() => Boolean(readCtx()?.dark));
  const [, forceUpdate] = useState(0);

  const refresh = useCallback(() => forceUpdate((n) => n + 1), []);
  // 稳定转发（与 refresh 同款）：订阅的建立 / 退订由消费方自管，Provider 重渲染不重挂订阅。
  const onDataChanged = useCallback(
    (cb: (payload: Record<string, unknown>) => void) => getBridge().onDataChanged(cb),
    [],
  );

  useEffect(() => {
    let cancelled = false;
    const bridge = getBridge();
    const offTheme = bridge.onTheme((theme) => {
      setDark(Boolean(theme.dark));
      // Apply host-pushed design tokens as CSS custom properties so styles.css / _ant.scss
      // can reference var(--bg), var(--border), etc. and match the host's appearance.
      if (theme.tokens) {
        const style = document.documentElement.style;
        for (const [name, value] of Object.entries(theme.tokens)) {
          if (typeof value === 'string' && value) style.setProperty(name, value);
        }
      }
    });
    const offContext = bridge.onContextChanged((raw) => {
      const next = normalizeContext(raw);
      if (cancelled || !next) return;
      setCtx((prev) => ({ ...prev, ...next }));
      if (next.dark !== undefined) setDark(next.dark);
    });

    // startHandshake only sends "ready"; RPCs wait for bridge.init internally. Fetching the latest
    // snapshot avoids rendering before project/version/language/theme context has arrived.
    bridge.startHandshake();
    void bridge.rpc<RawContext>('host.context', {}, 10000)
      .catch(() => getBridge().getContext())
      .then((raw) => {
        if (cancelled) return;
        const next = normalizeContext(raw);
        if (next) {
          setCtx((prev) => ({ ...prev, ...next }));
          if (next.dark !== undefined) setDark(next.dark);
        }
        setReady(true);
      });

    return () => {
      cancelled = true;
      offTheme();
      offContext();
    };
  }, []);

  const lang = ctx?.lang || 'zh';
  const versionId = ctx?.versionId || '';
  const scopePref = ctx?.scopePref || 'current';
  // 'all' means no projectVersionId filter; 'current' only applies when a version is selected.
  const scope: 'current' | 'all' = scopePref === 'current' && versionId ? 'current' : 'all';
  const { canWrite, reasonKey } = resolveWrite(ctx);

  const versions = ctx?.versions || [];
  const versionNames = useMemo(
    () => Object.fromEntries(versions.map((item) => [item.id, item.name])),
    [versions],
  );

  // Keep api.ts scope in sync before child queries run.
  useMemo(() => {
    updateScope({ lang, versionId, scope, projectId: ctx?.projectId || '', canWrite, readOnlyReasonKey: reasonKey, versionNames });
  }, [lang, versionId, scope, ctx?.projectId, canWrite, reasonKey, versionNames]);

  const t = getCopy(lang);

  const value: HostCtx = {
    ready, lang, dark, t,
    surface: ctx?.surface || 'page',
    projectId: ctx?.projectId || '',
    projectName: ctx?.projectName || '',
    versionId,
    versionName: ctx?.versionName || '',
    versions,
    versionNames,
    scopePref,
    canWrite, readOnlyReasonKey: reasonKey,
    navigation: ctx?.navigation || null,
    refresh,
    onDataChanged,
  };

  // Child effects should only query after the host's first context snapshot has landed.
  if (!ready) return <div style={{ minHeight: '100vh' }} />;

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useHost(): HostCtx {
  return useContext(Ctx);
}
