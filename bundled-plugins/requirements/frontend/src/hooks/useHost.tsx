import React, { createContext, useContext, useEffect, useState, useCallback, useMemo } from 'react';
import type { HostNavigation, Language } from '../types';
import { getBridge, updateScope } from '../api';
import { getCopy, type Copy } from '../i18n';

export interface HostVersion {
  id: string;
  name: string;
  status?: string;
}

export interface HostCtx {
  ready: boolean;
  lang: Language;
  dark: boolean;
  t: Copy;
  surface: 'page' | 'card';
  userDisplayName: string;
  projectId: string;
  projectName: string;
  versionId: string;
  versionName: string;
  versions: HostVersion[];
  versionNames: Record<string, string>;
  scopePref: 'current' | 'all';
  canWrite: boolean;
  readOnlyReasonKey: string;
  navigation: HostNavigation | null;
  refresh: () => void;
  /** 订阅宿主的 host.dataChanged 弱通知（AI 工具写本插件数据后触发）：返回退订函数。 */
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

  const user = asRecord(source.user);
  if (user) {
    next.userDisplayName = asText(user.displayName) || asText(user.id);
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
  if (navigation) next.navigation = navigation as HostNavigation;

  return next;
}

function readCtx(): Partial<HostCtx> | null {
  try { return normalizeContext(getBridge().getContext()); }
  catch { return null; }
}

/** WHTEST-1483 回归口径见函数内注释；导出仅供单测断言（宿主无版本时不再误判只读）。 */
export function resolveWrite(ctx: Partial<HostCtx> | null): { canWrite: boolean; reasonKey: string } {
  // WHTEST-1483：文档编辑（版本号 + 关联项目版本）不依赖顶栏选中的项目版本——宿主在项目
  // 尚无可用版本（versionId 为空）时也照常放行，否则「全部版本 / 无版本」项目里行内「编辑」
  // 入口被整段隐藏，关联项目版本永远改不了（后端 documents/update 本就不需要版本上下文）。
  // 只读仍由宿主下发的插件级只读标记决定（ctx.canWrite === false）。
  if (ctx?.canWrite === false) {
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
    (window as unknown as Record<string, unknown>).__REQ_HOST_BRIDGE_STARTED__ = true;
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

  // Keep api.ts scope in sync before child queries run.
  useMemo(() => {
    updateScope({ lang, versionId, scope, projectId: ctx?.projectId || '', canWrite, readOnlyReasonKey: reasonKey });
  }, [lang, versionId, scope, ctx?.projectId, canWrite, reasonKey]);

  const t = getCopy(lang);
  const versions = ctx?.versions || [];
  const versionNames = useMemo(
    () => Object.fromEntries(versions.map((item) => [item.id, item.name])),
    [versions],
  );

  const value: HostCtx = {
    ready, lang, dark, t,
    surface: ctx?.surface || 'page',
    userDisplayName: ctx?.userDisplayName || '',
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
