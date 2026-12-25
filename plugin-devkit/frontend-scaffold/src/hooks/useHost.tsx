import React, {
  createContext,
  useContext,
  useEffect,
  useState,
} from 'react';
import type { Language } from '../types';
import { getBridge, updateScope } from '../api';

interface HostContextValue {
  ready: boolean;
  lang: Language;
  dark: boolean;
  surface: 'page' | 'card';
  projectId: string;
  projectName: string;
  versionId: string;
  versionName: string;
  scopePref: 'current' | 'all';
  canWrite: boolean;
  readOnlyReasonKey: string;
  navigation: Record<string, string> | null;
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
  if (rawVersionId) {
    next.versionId = rawVersionId;
    const versions = Array.isArray(source.versions) ? source.versions : [];
    const named = versions.map(asRecord).find((item) => item && asText(item?.id) === rawVersionId);
    next.versionName = asText(version?.name) || asText(named?.name) || asText(source.versionName);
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
    // 独立运行（pnpm dev 直开，不在宿主 iframe 里）：window.parent 就是自己，宿主永远不会回
    // bridge.init，rpc 的超时也在握手套里、同样永不触发——继续等只会整页空白。直接按本地缺省
    // 上下文进入就绪态，让示例页可以脱离宿主预览（theme-fallbacks.css 提供缺省 token）。
    if (window.parent === window) {
      setReady(true);
      return;
    }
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
  const activeScope: 'current' | 'all' = scopePref === 'current' && rawVersionId ? 'current' : 'all';
  const canWrite = context?.canWrite ?? true;
  const readOnlyReasonKey = context?.readOnlyReasonKey || '';

  useEffect(() => {
    updateScope({
      lang,
      versionId: rawVersionId,
      scope: activeScope,
      projectId: context?.projectId || '',
      canWrite,
      readOnlyReasonKey,
    });
  }, [
    activeScope,
    canWrite,
    context?.projectId,
    lang,
    rawVersionId,
    readOnlyReasonKey,
  ]);

  const value: HostContextValue = {
    ready,
    lang,
    dark,
    surface: context?.surface || 'page',
    projectId: context?.projectId || '',
    projectName: context?.projectName || '',
    versionId: rawVersionId,
    versionName: context?.versionName || '',
    scopePref,
    canWrite,
    readOnlyReasonKey,
    navigation: context?.navigation || null,
  };

  if (!ready) return <div style={{ minHeight: '100vh' }} />;
  return <Context.Provider value={value}>{children}</Context.Provider>;
}

export function useHost(): HostContextValue {
  return useContext(Context);
}

export type { HostContextValue };
