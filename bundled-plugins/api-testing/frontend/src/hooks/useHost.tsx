import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from 'react';
import type { Language } from '../types';
import { getBridge, updateScope } from '../api';

interface HostVersion {
  id: string;
  name: string;
  status?: string;
}

interface HostContextValue {
  ready: boolean;
  lang: Language;
  dark: boolean;
  surface: 'page' | 'card';
  projectId: string;
  projectName: string;
  versionId: string;
  versionName: string;
  versions: HostVersion[];
  /** 版本 id → 展示名（全部版本范围下行内标版本用，版本范围挑选口径）。 */
  versionNames: Record<string, string>;
  scopePref: 'current' | 'all';
  canWrite: boolean;
  readOnlyReasonKey: string;
  navigation: Record<string, string> | null;
  /** 订阅宿主的 host.dataChanged 弱通知（AI 写工具落库 / 需求坐标变化后触发）：返回退订函数。 */
  onDataChanged: (cb: (payload: Record<string, unknown>) => void) => () => void;
}

type RawContext = Record<string, unknown>;
const Context = createContext<HostContextValue>(null!);

function asRecord(value: unknown): RawContext | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as RawContext)
    : null;
}

function asText(value: unknown): string {
  return typeof value === 'string'
    ? value
    : typeof value === 'number'
      ? String(value)
      : '';
}

function normalizeContext(raw: unknown): Partial<HostContextValue> | null {
  const source = asRecord(raw);
  if (!source) return null;
  const next: Partial<HostContextValue> = {};

  if (source.surface === 'card' || source.surface === 'page') next.surface = source.surface;
  if (source.mode === 'dark' || source.mode === 'light') next.dark = source.mode === 'dark';
  if (source.language === 'zh' || source.language === 'en') next.lang = source.language;
  if (typeof source.canWrite === 'boolean') next.canWrite = source.canWrite;
  if (typeof source.readOnlyReasonKey === 'string') next.readOnlyReasonKey = source.readOnlyReasonKey;

  const project = asRecord(source.project);
  if (project) {
    next.projectId = asText(project.id);
    next.projectName = asText(project.name) || next.projectId;
  } else if (typeof source.projectId === 'string') {
    next.projectId = source.projectId;
    next.projectName = asText(source.projectName) || source.projectId;
  }

  const version = asRecord(source.version);
  const rawVersionId = asText(version?.id) || asText(source.versionId);
  // Every version of the project (id / name / status): the clone dialog lists them.
  next.versions = (Array.isArray(source.versions) ? source.versions : [])
    .map(asRecord)
    .filter((item): item is RawContext => Boolean(item && asText(item.id)))
    .map((item) => ({
      id: asText(item.id),
      name: asText(item.name) || asText(item.id),
      status: asText(item.status),
    }));
  if (rawVersionId) {
    next.versionId = rawVersionId;
    const named = next.versions.find((item) => item.id === rawVersionId);
    next.versionName = asText(version?.name) || named?.name || asText(source.versionName);
  } else {
    next.versionId = '';
    next.versionName = '';
  }

  next.scopePref = source.versionScope === 'all' ? 'all' : 'current';

  const navigation = asRecord(source.navigation);
  if (navigation) {
    next.navigation = Object.fromEntries(
      Object.entries(navigation)
        .filter(([, value]) => typeof value === 'string')
        .map(([key, value]) => [key, String(value)]),
    );
  }

  return next;
}

function readInitialContext(): Partial<HostContextValue> | null {
  try {
    return normalizeContext(getBridge().getContext());
  } catch {
    return null;
  }
}

export function HostProvider({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false);
  const [context, setContext] = useState<Partial<HostContextValue> | null>(readInitialContext);
  const [dark, setDark] = useState(() => Boolean(readInitialContext()?.dark));

  useEffect(() => {
    let cancelled = false;
    const bridge = getBridge();
    const offTheme = bridge.onTheme((theme) => {
      setDark(Boolean(theme.dark));
      if (!theme.tokens) return;
      const rootStyle = document.documentElement.style;
      for (const [name, value] of Object.entries(theme.tokens)) {
        if (typeof value === 'string' && value) rootStyle.setProperty(name, value);
      }
    });
    const offContext = bridge.onContextChanged((raw) => {
      const next = normalizeContext(raw);
      if (cancelled || !next) return;
      setContext((prev) => ({ ...prev, ...next }));
      if (next.dark !== undefined) setDark(next.dark);
    });

    bridge.startHandshake();
    void bridge
      .rpc<RawContext>('host.context', {}, 10000)
      .catch(() => bridge.getContext())
      .then((raw) => {
        if (cancelled) return;
        const next = normalizeContext(raw);
        if (next) {
          setContext((prev) => ({ ...prev, ...next }));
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

  const lang = context?.lang || 'zh';
  const rawVersionId = context?.versionId || '';
  const scopePref = context?.scopePref || 'current';
  const canWrite = context?.canWrite ?? true;
  const readOnlyReasonKey = context?.readOnlyReasonKey || '';
  const versionNames = useMemo(
    () =>
      Object.fromEntries(
        (context?.versions || []).map((item) => [item.id, item.name]),
      ),
    [context?.versions],
  );

  // 稳定转发（Provider 重渲染不换函数引用，避免消费方 effect 反复重挂订阅）；
  // 订阅的建立 / 退订由消费方自管。
  const onDataChanged = useCallback(
    (cb: (payload: Record<string, unknown>) => void) => getBridge().onDataChanged(cb),
    [],
  );

  useMemo(() => {
    // The api-testing RPC layer derives the effective scope itself (`current` only with a
    // version); React renders nothing before `ready`, so the vanilla async version-grace
    // window has no page to bridge here.
    updateScope({ lang, versionId: rawVersionId, scopePref, versionWait: false });
  }, [lang, rawVersionId, scopePref]);

  const value: HostContextValue = {
    ready,
    lang,
    dark,
    surface: context?.surface || 'page',
    projectId: context?.projectId || '',
    projectName: context?.projectName || '',
    versionId: rawVersionId,
    versionName: context?.versionName || '',
    versions: context?.versions || [],
    versionNames,
    scopePref,
    canWrite,
    readOnlyReasonKey,
    navigation: context?.navigation || null,
    onDataChanged,
  };

  if (!ready) return <div style={{ minHeight: '100vh' }} />;
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useHost(): HostContextValue {
  return useContext(Context);
}

export type { HostContextValue };
