import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, App as AntdApp, Button, Segmented, Select } from 'antd';
import { Cloud, Layers, RefreshCw } from 'lucide-react';
import { errorMessage, retrySetup } from '../api';
import { AppIcon } from '../components';
import { matchLegacy } from '../environment';
import { usePluginModalMask } from '../hooks/usePluginModalMask';
import { CasesTab } from '../pages/ui-automation/cases/CasesTab';
import { CaseEditor } from '../pages/ui-automation/case-editor/CaseEditor';
import { RunDetail } from '../pages/ui-automation/runs/RunDetail';
import { RunsTab } from '../pages/ui-automation/runs/RunsTab';
import { StartRunDialog } from '../pages/ui-automation/runs/StartRunDialog';
import { SuitesTab } from '../pages/ui-automation/suites/SuitesTab';
import type { TabKey } from '../types';
import { num } from '../utils';
import { CloneVersionDialog } from './CloneVersionDialog';
import { useUiApp } from './context';
import { Lightbox } from './Lightbox';
import { ScriptPreview } from './ScriptPreview';

const ENV_NONE = '__none__';

const TABS: TabKey[] = ['cases', 'suites', 'runs'];
type SearchTab = 'cases' | 'suites';

export function UiAppShell() {
  const app = useUiApp();
  const { host, status, setupState, refreshStatus, env, nodes, tab, switchTab, view } = app;
  const copy = host.t;
  const { message } = AntdApp.useApp();
  usePluginModalMask(true);

  const tabLabel: Record<TabKey, string> = {
    cases: copy.tabCases,
    suites: copy.tabSuites,
    runs: copy.tabRuns,
  };
  const searchPlaceholder: Record<SearchTab, string> = {
    cases: copy.searchCases,
    suites: copy.searchSuites,
  };

  /* ---------- Per-tab search with 250ms debounce ---------- */
  const [keywords, setKeywords] = useState<Record<SearchTab, string>>({ cases: '', suites: '' });
  const [searchTexts, setSearchTexts] = useState<Record<SearchTab, string>>({ cases: '', suites: '' });
  const searchTimer = useRef<number | null>(null);
  const activeSearchTab: SearchTab | null = tab === 'runs' ? null : tab;

  const commitKeyword = useCallback((target: SearchTab, value: string) => {
    setKeywords((prev) => (prev[target] === value ? prev : { ...prev, [target]: value }));
  }, []);

  useEffect(() => () => {
    if (searchTimer.current !== null) window.clearTimeout(searchTimer.current);
  }, []);

  const onSearchChange = useCallback((value: string) => {
    const target = activeSearchTab;
    if (!target) return;
    setSearchTexts((prev) => ({ ...prev, [target]: value }));
    if (searchTimer.current !== null) window.clearTimeout(searchTimer.current);
    if (value === '') {
      searchTimer.current = null;
      commitKeyword(target, '');
      return;
    }
    searchTimer.current = window.setTimeout(() => {
      searchTimer.current = null;
      commitKeyword(target, value);
    }, 250);
  }, [activeSearchTab, commitKeyword]);

  const handleTabChange = useCallback((nextKey: string) => {
    const next = nextKey as TabKey;
    if (next === tab) return;
    if (tab !== 'runs') {
      if (searchTimer.current !== null) {
        window.clearTimeout(searchTimer.current);
        searchTimer.current = null;
      }
      commitKeyword(tab, searchTexts[tab]);
    }
    switchTab(next);
  }, [tab, switchTab, commitKeyword, searchTexts]);

  /* ---------- Header actions ---------- */
  const [cloneOpen, setCloneOpen] = useState(false);
  const [retryingSetup, setRetryingSetup] = useState(false);

  const counts = status?.counts || null;
  const hasVersion = Boolean(host.versionId);
  const otherVersions = (host.versions || []).filter((v) => v && v.id && v.id !== host.versionId);
  const currentScope = host.scopePref === 'current' && hasVersion;
  const isEmptyVersion = Boolean(
    status && hasVersion && currentScope && counts && !counts.cases && !counts.suites,
  );
  const showClone = isEmptyVersion && otherVersions.length > 0;

  const onRetrySetup = async () => {
    setRetryingSetup(true);
    try {
      await retrySetup();
      message.info(copy.engineInstalling);
      await refreshStatus();
    } catch (err) {
      message.error(errorMessage(err, host.lang));
    } finally {
      setRetryingSetup(false);
    }
  };

  /* ---------- Notices ---------- */
  const migrationItems = env.loaded && env.legacy.length
    ? matchLegacy(env.legacy, env.envs).map((item) =>
        copy.envMigratedItem(item.name, item.baseUrl, item.match ? item.match.name : ''),
      )
    : [];
  const showMigration = env.loaded && env.legacy.length > 0 && !env.migrationDismissed;

  let envGuide: { type: 'info' | 'warning' | 'error'; text: string } | null = null;
  if (env.loaded) {
    if (env.error && !env.envs.length) {
      envGuide = { type: 'error', text: copy.envLoadFailed(errorMessage(env.error, host.lang)) };
    } else if (!env.envs.length) {
      envGuide = { type: 'info', text: copy.envNoneHint };
    } else if (env.missing) {
      envGuide = { type: 'warning', text: copy.envMissingHint(env.missing.name, env.missing.baseUrl) };
    }
  }

  let scopeNotice: string = '';
  if (!hasVersion) scopeNotice = copy.versionRequired;
  else if (!host.canWrite) scopeNotice = copy.errorCodes[host.readOnlyReasonKey] || copy.readOnlyHint;

  const engine = status?.engine;
  const statusOnline = status && status.onlineNodeCount !== undefined && status.onlineNodeCount !== null
    ? Number(status.onlineNodeCount)
    : NaN;
  const onlineCount = Number.isFinite(statusOnline) ? statusOnline : nodes.online().length;
  let engineBanner: { type: 'info' | 'warning'; text: string; showRetry: boolean } | null = null;
  if (engine && engine.ready) {
    engineBanner = null;
  } else if (setupState && (setupState.state === 'installing' || setupState.state === 'initializing')) {
    engineBanner = { type: 'info', text: setupState.message || copy.engineInstalling, showRetry: false };
  } else if (engine && !engine.ready && onlineCount === 0) {
    // 只有真正阻断用例执行的状态才出横幅：引擎未就绪且无在线节点。有在线节点时节点模式
    // 不受引擎就绪度影响，不再出常驻解释性提示（WHTEST-2303）。
    engineBanner = {
      type: 'warning',
      text: copy.engineMissingTitle + '：' + (engine.hint || ''),
      showRetry: true,
    };
  }


  // 页签 = Segmented 胶囊分段（t-1265，与接口测试页同款；AntDesign §2.1）：选项由常量
  // 顺序数组 map 生成，label 内嵌实时计数徽标。
  const tabOptions = TABS.map((key) => ({
    value: key,
    label: (
      <span className="ua-tab-label">
        {tabLabel[key]}
        {counts && counts[key] !== undefined ? (
          <span className="ua-tab-count">{num(counts[key])}</span>
        ) : null}
      </span>
    ),
  }));

  // 搜索框下沉到各页签工具条（t-1267）：状态仍由壳层持有，经 props 下发绑定；
  // runs 页签无搜索（activeSearchTab 为 null），跨页签清空 / 切页签提交语义不变。
  const tabSearch = activeSearchTab
    ? {
        value: searchTexts[activeSearchTab],
        placeholder: searchPlaceholder[activeSearchTab],
        ariaLabel: searchPlaceholder[activeSearchTab],
        onChange: onSearchChange,
      }
    : null;

  const contextKey = [host.projectId, host.versionId, host.scopePref, host.lang, app.dataVersion].join('|');

  const handleCaseSaved = useCallback(() => {
    app.closeCaseEditor();
    void app.afterWrite('all');
    app.bumpDataVersion();
  }, [app]);

  const handleRunStarted = useCallback((runId: string) => {
    app.closeStartRunDialog();
    app.switchTab('runs');
    app.openRunDetail(runId);
    void app.afterWrite('status');
    app.bumpDataVersion();
  }, [app]);

  // 环境 + 克隆工具条绑定（t-1302）：壳层持有状态，经 props 下放到各页签工具条右侧
  // （参照 TabSearchBoxProps 先例，渲染与 i18n 收口在壳层，三个页签一致）。
  const envBar = (
    <>
      <div className="ua-head-tools">
        {/* <AppIcon icon={Cloud} size={16} /> */}
        <Select
          className="ua-env-select"
          value={env.currentId || ENV_NONE}
          onChange={(value) => env.selectEnv(value === ENV_NONE ? '' : String(value))}
          aria-label={copy.envSelectLabel}
          prefix={<AppIcon icon={Cloud} size={14} />}
          options={[
            { value: ENV_NONE, label: copy.envNone },
            ...env.envs.map((option) => ({ value: option.id, label: option.name })),
          ]}
        />
      </div>
      {showClone ? (
        <Button disabled={!host.canWrite} onClick={() => setCloneOpen(true)}>
          <AppIcon icon={Layers} size={14} />
          <span>{copy.cloneVersion}</span>
        </Button>
      ) : null}
    </>
  );

  // CaseEditor 是 Modal，ScriptPreview / RunDetail 是 Drawer：三者都 Portal 到 body。
  // 主页面必须常驻，否则 #root 只剩 App 外壳，蒙版底下就是空白。
  const caseEditor = view.kind === 'case-editor'
    ? { caseId: view.caseId, onClose: app.closeCaseEditor, onSaved: handleCaseSaved }
    : null;
  const scriptPreview = view.kind === 'script-preview'
    ? { opts: view.opts, onClose: app.closeScriptPreview }
    : null;
  const runDetail = view.kind === 'run-detail'
    ? { runId: view.runId, onClose: app.closeRunDetail }
    : null;
  const mainNode = (
    <main className="ua-app ua-page">
      <header className="ua-header">
        {/* 页签行（t-1305）：Segmented 页签在左，环境选择器 → 克隆版本在右（同一行）。 */}
        <div className="ua-header-row">
          <h1 className="page-title">{copy.pageTitle}</h1>
          <Segmented<TabKey>
            className="ua-tabs"
            aria-label={copy.tabsLabel}
            value={tab}
            onChange={handleTabChange}
            options={tabOptions}
          />
          <div className="ua-tab-envbar">{envBar}</div>
        </div>
        <div className="ua-notices">
          {showMigration ? (
            <Alert
              className="ua-notice"
              type="info"
              showIcon
              title={<span>{copy.envMigratedIntro}{copy.envMigratedList(migrationItems)}</span>}
              action={<Button onClick={env.dismissMigration}>{copy.envMigrateDismiss}</Button>}
            />
          ) : null}
          {envGuide ? (
            <Alert className="ua-notice" type={envGuide.type} showIcon title={envGuide.text} />
          ) : null}
          {scopeNotice ? (
            <Alert className="ua-notice" type="warning" showIcon title={scopeNotice} />
          ) : null}
          {engineBanner ? (
            <Alert
              className="ua-notice"
              type={engineBanner.type}
              showIcon
              title={engineBanner.text}
              action={(
                <div className="ua-notice-actions">
                  {engineBanner.showRetry ? (
                    <Button loading={retryingSetup} onClick={() => void onRetrySetup()}>
                      {copy.engineRetrySetup}
                    </Button>
                  ) : null}
                  <Button onClick={() => void refreshStatus()}>
                    <AppIcon icon={RefreshCw} size={12} />
                    <span>{copy.engineRefresh}</span>
                  </Button>
                </div>
              )}
            />
          ) : null}
        </div>
      </header>
      <section className="ua-panel" role="tabpanel">
        {tab === 'cases' ? <CasesTab key={contextKey + '|cases'} keyword={keywords.cases} search={tabSearch ?? undefined} /> : null}
        {tab === 'suites' ? <SuitesTab key={contextKey + '|suites'} keyword={keywords.suites} search={tabSearch ?? undefined} /> : null}
        {tab === 'runs' ? <RunsTab key={contextKey + '|runs'} /> : null}
      </section>
    </main>
  );
  return (
    <>
      {mainNode}
      {caseEditor ? (
        <CaseEditor caseId={caseEditor.caseId} onClose={caseEditor.onClose} onSaved={caseEditor.onSaved} />
      ) : null}
      {scriptPreview ? (
        <ScriptPreview opts={scriptPreview.opts} environmentId={env.currentId} onClose={scriptPreview.onClose} />
      ) : null}
      {runDetail ? (
        <RunDetail runId={runDetail.runId} onClose={runDetail.onClose} />
      ) : null}

      {app.startRunDialog ? (
        <StartRunDialog
          caseIds={app.startRunDialog.caseIds || []}
          suiteIds={app.startRunDialog.suiteIds || []}
          onClose={app.closeStartRunDialog}
          onStarted={handleRunStarted}
        />
      ) : null}
      <CloneVersionDialog open={cloneOpen} onClose={() => setCloneOpen(false)} />
      <Lightbox artifactId={app.lightboxArtifactId} onClose={app.closeShot} />
    </>
  );
}
