import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { Language } from '../types';
import { fetchHostContext, getBridge } from '../api';
import { getCopy, type Copy } from '../i18n';

/**
 * Host handshake for a platform-scope (iframe) plugin: bridge session setup,
 * live theme tokens, and the language / dark-mode context. Voice-input has no
 * project or version semantics, so the context stays intentionally lean.
 */
export interface HostCtx {
  ready: boolean;
  lang: Language;
  dark: boolean;
  t: Copy;
  surface: 'page' | 'card';
  refresh: () => void;
}

type RawContext = Record<string, unknown>;
const Ctx = createContext<HostCtx>(null!);

function normalizeContext(raw: unknown): Partial<HostCtx> | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const source = raw as RawContext;
  const next: Partial<HostCtx> = {};
  if (source.mode === 'dark' || source.mode === 'light') next.dark = source.mode === 'dark';
  if (source.language === 'zh' || source.language === 'en') next.lang = source.language;
  if (source.surface === 'card' || source.surface === 'page') next.surface = source.surface;
  return next;
}

function readCtx(): Partial<HostCtx> | null {
  try {
    return normalizeContext(getBridge().getContext());
  } catch {
    return null;
  }
}

export function HostProvider({ children }: { children: React.ReactNode }) {
  const [ready, setReady] = useState(false);
  const [ctx, setCtx] = useState<Partial<HostCtx> | null>(null);
  const [dark, setDark] = useState(() => Boolean(readCtx()?.dark));
  const [, forceUpdate] = useState(0);

  const refresh = useCallback(() => forceUpdate((n) => n + 1), []);

  useEffect(() => {
    let cancelled = false;
    const bridge = getBridge();
    const offTheme = bridge.onTheme((theme) => {
      setDark(Boolean(theme.dark));
      // Apply host-pushed design tokens as CSS custom properties so styles.css can
      // reference var(--bg), var(--border), etc. and match the host appearance.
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

    // startHandshake only sends "ready"; RPCs wait for bridge.init internally.
    bridge.startHandshake();
    void fetchHostContext()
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
  const t = getCopy(lang);

  const value: HostCtx = useMemo(
    () => ({
      ready,
      lang,
      dark,
      t,
      surface: ctx?.surface || 'page',
      refresh,
    }),
    [ready, lang, dark, t, ctx?.surface, refresh],
  );

  // Child effects should only query after the host's first context snapshot has landed.
  if (!ready) return <div style={{ minHeight: '100vh' }} />;

  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}

export function useHost(): HostCtx {
  return useContext(Ctx);
}
