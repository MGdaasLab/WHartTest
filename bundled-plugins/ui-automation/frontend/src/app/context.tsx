import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from 'react';
import { read, setupStatus } from '../api';
import { useHost } from '../hooks/useHost';
import { useEnvironment } from '../hooks/useEnvironment';
import { useExecutionNodes } from '../hooks/useExecutionNodes';
import type {
  AfterWriteScope,
  ScriptPreviewOptions,
  StartRunOptions,
  UiAppContextValue,
  UiAppView,
} from './contracts';
import type {
  SetupState,
  StatusResponse,
  TabKey,
} from '../types';

const UiAppContext = createContext<UiAppContextValue | null>(null);

export function UiAppProvider({ children }: { children: React.ReactNode }) {
  const host = useHost();
  const envState = useEnvironment();
  const nodesState = useExecutionNodes(host);
  const { reload: reloadEnv } = envState;
  const { reload: reloadNodes } = nodesState;

  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [setupState, setSetupState] = useState<SetupState | null>(null);
  const statusSeq = useRef(0);

  const refreshStatus = useCallback(async () => {
    const seq = ++statusSeq.current;
    let nextStatus: StatusResponse | null = null;
    let hasStatus = false;
    try {
      // listExecutionNodes lets the host inject visible nodes so status.onlineNodeCount is accurate.
      const res = await read<StatusResponse>('status', { listExecutionNodes: '1' });
      nextStatus = res || null;
      hasStatus = true;
    } catch {
      /* keep the previous status */
    }
    if (seq === statusSeq.current && hasStatus) setStatus(nextStatus);
    try {
      const setup = await setupStatus();
      if (seq === statusSeq.current) setSetupState(setup || null);
    } catch {
      /* optional host setup status */
    }
  }, []);

  const [tab, setTab] = useState<TabKey>('cases');
  const switchTab = useCallback((next: TabKey) => setTab(next), []);

  const [dataVersion, setDataVersion] = useState(0);
  const bumpDataVersion = useCallback(() => setDataVersion((n) => n + 1), []);

  const afterWrite = useCallback(async (scope: AfterWriteScope | AfterWriteScope[] = 'all') => {
    const scopes = Array.isArray(scope) ? scope : [scope];
    const all = scopes.includes('all');
    const tasks: Promise<unknown>[] = [];
    if (all || scopes.includes('status')) tasks.push(refreshStatus());
    if (all || scopes.includes('env')) tasks.push(reloadEnv());
    if (scopes.includes('nodes')) tasks.push(reloadNodes());
    await Promise.all(tasks);
  }, [refreshStatus, reloadEnv, reloadNodes]);

  const [view, setView] = useState<UiAppView>({ kind: 'main' });
  const openCaseEditor = useCallback((caseId: string | null) => {
    setView({ kind: 'case-editor', caseId });
  }, []);
  const closeCaseEditor = useCallback(() => setView({ kind: 'main' }), []);
  const openScriptPreview = useCallback((opts: ScriptPreviewOptions) => {
    setView({ kind: 'script-preview', opts });
  }, []);
  const closeScriptPreview = useCallback(() => setView({ kind: 'main' }), []);
  const openRunDetail = useCallback((runId: string) => {
    setView({ kind: 'run-detail', runId });
  }, []);
  const closeRunDetail = useCallback(() => setView({ kind: 'main' }), []);

  const [startRunDialog, setStartRunDialog] = useState<StartRunOptions | null>(null);
  const openStartRunDialog = useCallback((opts: StartRunOptions = {}) => {
    setStartRunDialog({
      caseIds: Array.isArray(opts.caseIds) ? opts.caseIds : [],
      suiteIds: Array.isArray(opts.suiteIds) ? opts.suiteIds : [],
    });
  }, []);
  const closeStartRunDialog = useCallback(() => setStartRunDialog(null), []);

  const [lightboxArtifactId, setLightboxArtifactId] = useState<string | null>(null);
  const showShot = useCallback((artifactId: string) => {
    setLightboxArtifactId(String(artifactId || '') || null);
  }, []);
  const closeShot = useCallback(() => setLightboxArtifactId(null), []);

  // Load everything the shell owns on startup and whenever the host context identity changes.
  const lastContextKey = useRef('');
  useEffect(() => {
    const key = [host.projectId, host.versionId, host.scopePref, host.lang].join('|');
    if (lastContextKey.current === key) return;
    lastContextKey.current = key;
    void refreshStatus();
    void reloadEnv();
    void reloadNodes();
  }, [
    host.projectId,
    host.versionId,
    host.scopePref,
    host.lang,
    refreshStatus,
    reloadEnv,
    reloadNodes,
  ]);

  // AI 对话工具落库本插件数据（生成 / 修复 / 执行编排工具 done 即已落库）后的静默刷新
  // （host.dataChanged 弱通知，at-most-once）：bump 数据版本让当前页签按壳层 contextKey
  // 整挂重拉（与克隆 / 保存用例后的刷新同一条路），顺带刷状态徽标；不打扰（不弹消息）。
  useEffect(() => {
    return host.onDataChanged(() => {
      bumpDataVersion();
      void refreshStatus();
    });
  }, [host.onDataChanged, bumpDataVersion, refreshStatus]);

  const value: UiAppContextValue = {
    host,
    status,
    setupState,
    refreshStatus,
    env: envState,
    nodes: nodesState,
    tab,
    switchTab,
    dataVersion,
    bumpDataVersion,
    afterWrite,
    view,
    openCaseEditor,
    closeCaseEditor,
    openScriptPreview,
    closeScriptPreview,
    openRunDetail,
    closeRunDetail,
    startRunDialog,
    openStartRunDialog,
    closeStartRunDialog,
    lightboxArtifactId,
    showShot,
    closeShot,
  };

  return <UiAppContext.Provider value={value}>{children}</UiAppContext.Provider>;
}

/**
 * Access the shell context. Only valid inside UiAppProvider (the page surface).
 * For toasts / confirms use antd's App.useApp() (message / modal) — the shell is wrapped in <App>.
 */
export function useUiApp(): UiAppContextValue {
  const ctx = useContext(UiAppContext);
  if (!ctx) throw new Error('useUiApp must be used within UiAppProvider');
  return ctx;
}
