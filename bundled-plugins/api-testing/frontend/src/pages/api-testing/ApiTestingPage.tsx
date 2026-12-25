/**
 * Page shell: page title + environment selector, Ant Design Segmented tab bar and the five
 * workspace tabs (apis / scenarios / models / suites / runs). Each tab owns its toolbar and
 * actions; the shell only shares data-invalidation (revision) and write fan-out (afterWrite).
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Segmented, Select } from 'antd';
import { Cloud, Server } from 'lucide-react';
import { AppIcon } from '../../components/icon/AppIcon';
import { useHost } from '../../hooks/useHost';
import { useEnvs } from '../../hooks/useEnvs';
import { getCopy } from '../../i18n';
import { canWriteLibrary, computeScope, read, resetInteropSession, write } from '../../api';
import { ENV_NONE } from '../../constants';
import { num } from '../../utils/format';
import { CloneDialog } from './components/CloneDialog';
import { AiDialog } from './components/AiDialog';
import { RunDialog, type RunDialogPreset } from './components/RunDialog';
import { ApiTab } from './ApiTab';
import { ScenariosTab } from './ScenariosTab';
import { ModelsTab } from './ModelsTab';
import { RunsTab } from './RunsTab';
import { SuitesTab } from './SuitesTab';

export type TabKey = 'apis' | 'scenarios' | 'models' | 'runs' | 'suites';
const TABS: TabKey[] = ['apis', 'scenarios', 'models', 'suites', 'runs'];

/** Latest `status` result: tab badges, default environment id, the active run. */
export interface StatusView {
  hasVersion?: boolean;
  versionScope?: string;
  counts?: { apis: number; tests: number; scenarios: number; models: number; environments: number; runs: number; suites: number };
  lastRun?: { id: string; code: string; name?: string; status?: string; passRate?: number } | null;
  defaultEnvironmentId?: string | null;
  activeRunId?: string | null;
}

export interface TabProps {
  active: boolean;
  /** Bumped when another tab wrote data; the tab reloads when it becomes visible again. */
  revision: number;
  /** `${projectId}|${scopePref}|${versionId}` — a change means "reload everything". */
  scopeKey: string;
  status: StatusView | null;
  afterWrite: (source: TabKey) => void;
  openClone: () => void;
  /** 切换页签（AI 生成结果页的「查看」跳转用）；缺省时跳转按钮照常关闭弹窗但不切页签。 */
  onSwitchTab?: (key: TabKey) => void;
}

const TAB_LABEL_KEY: Record<TabKey, 'tabApis' | 'tabScenarios' | 'tabModels' | 'tabRuns' | 'tabSuites'> = {
  apis: 'tabApis',
  scenarios: 'tabScenarios',
  models: 'tabModels',
  runs: 'tabRuns',
  suites: 'tabSuites',
};
const TAB_COUNT_KEY: Record<TabKey, 'apis' | 'scenarios' | 'models' | 'runs' | 'suites'> = {
  apis: 'apis',
  scenarios: 'scenarios',
  models: 'models',
  runs: 'runs',
  suites: 'suites',
};

export function ApiTestingPage() {
  const host = useHost();
  const t = getCopy(host.lang);
  const envs = useEnvs();
  const [tab, setTab] = useState<TabKey>('apis');
  const [status, setStatus] = useState<StatusView | null>(null);
  const [statusSeq, bumpStatus] = useState(0);
  const [revisions, setRevisions] = useState<Record<TabKey, number>>({ apis: 0, scenarios: 0, models: 0, runs: 0, suites: 0 });
  const [cloneOpen, setCloneOpen] = useState(false);
  const [runDialog, setRunDialog] = useState<{ open: boolean; preset?: RunDialogPreset }>({ open: false });
  const [aiOpen, setAiOpen] = useState(false);
  const [openRunId, setOpenRunId] = useState('');

  const scopeKey = `${host.projectId}|${host.scopePref}|${host.versionId}`;

  const refreshStatus = useCallback(() => {
    bumpStatus((n) => n + 1);
  }, []);

  useEffect(() => {
    let stale = false;
    read('status')
      .then((res) => {
        if (stale) return;
        setStatus((res as StatusView) || null);
      })
      .catch(() => {
        if (stale) return;
        setStatus(null);
      });
    return () => {
      stale = true;
    };
  }, [statusSeq, scopeKey]);

  const afterWrite = useCallback(
    (source: TabKey) => {
      refreshStatus();
      setRevisions((current) => {
        const next = { ...current };
        for (const other of TABS) if (other !== source) next[other] += 1;
        return next;
      });
    },
    [refreshStatus],
  );

  // AI 对话工具落库本插件数据（生成编排工具 done 即整单落库）或改了需求坐标等源数据后的
  // 静默刷新（host.dataChanged 弱通知，at-most-once）：先丢掉需求坐标页内缓存，再刷状态徽标
  // 并扇出全部页签重拉，不打扰（不弹消息）。与 AiDialog 监视器的 onDone 路径互为双保险，
  // 生成在抽屉 / 完整对话页跑完时页面不落后于数据。
  useEffect(() => {
    return host.onDataChanged(() => {
      resetInteropSession();
      refreshStatus();
      setRevisions((current) => {
        const next = { ...current };
        for (const key of TABS) next[key] += 1;
        return next;
      });
    });
  }, [host.onDataChanged, refreshStatus]);

  // Project change: the page session resets — interop caches, environments.
  const projectRef = useRef(host.projectId);
  useEffect(() => {
    if (projectRef.current === host.projectId) return;
    projectRef.current = host.projectId;
    resetInteropSession();
    envs.reset();
    setTab('apis');
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [host.projectId]);

  // 宿主深链：通知中心的「执行结束」带 ?runId=<执行 id>，宿主经 host.context 的 navigation 交进来。
  // 有这个参数就切到执行记录并打开那次执行；参数没变时不再重开（关掉详情后不会被后续的上下文推送再弹开）。
  const navigationRunId = (host.navigation?.runId || '').trim();
  useEffect(() => {
    if (!navigationRunId) return;
    setTab('runs');
    setOpenRunId(navigationRunId);
  }, [navigationRunId]);

  const openClone = useCallback(() => setCloneOpen(true), []);
  const cloneDone = useCallback(() => {
    setCloneOpen(false);
    refreshStatus();
    setRevisions(({ apis, scenarios, models, runs, suites }) => ({
      apis: apis + 1,
      scenarios: scenarios + 1,
      models: models + 1,
      runs: runs + 1,
      suites: suites + 1,
    }));
  }, [refreshStatus]);

  const tabProps: Omit<TabProps, 'active' | 'revision'> = useMemo(
    () => ({ scopeKey, status, afterWrite, openClone, onSwitchTab: setTab }),
    [scopeKey, status, afterWrite, openClone],
  );

  const tabOptions = TABS.map((key) => {
    const count = status?.counts ? (status.counts as unknown as Record<string, number>)[TAB_COUNT_KEY[key]] : undefined;
    return {
      value: key,
      label: (
        <span className="at-tab-label">
          <span>{t[TAB_LABEL_KEY[key]]}</span>
          {count !== undefined && count !== null ? <span className="at-tab-count">{num(count)}</span> : null}
        </span>
      ),
    };
  });

  const showScopeNotice = !host.versionId;

  return (
    <main className="at-app" data-surface="page">
      <header className="at-head">
        <div className="at-head-row">
          <h1 className="page-title">{t.pageTitle}</h1>
          <Segmented
            className="at-tabs"
            aria-label={t.tabsLabel}
            value={tab}
            onChange={(value) => setTab(value as TabKey)}
            options={tabOptions}
          />
          <div className="at-head-tools">
            <Select
              className="at-env-select"
              value={envs.envChoice}
              onChange={(value) => envs.selectEnv(String(value))}
              aria-label={t.envSelectLabel}
              prefix={<AppIcon icon={Cloud} size={14} />}
              options={[
                { value: ENV_NONE, label: t.envNone },
                ...envs.envs.map((env) => ({ value: env.id, label: env.name })),
              ]}
            />
            {envs.nodes.length > 0 ? (
              <Select
                className="at-env-select"
                value={envs.selectedNodeId}
                onChange={(value) => envs.selectNode(String(value ?? ''))}
                aria-label={t.nodeSelectLabel}
                prefix={<AppIcon icon={Server} size={14} />}
                options={[
                  { value: '', label: t.nodeServerDefault },
                  ...envs.nodes.map((node) => ({
                    value: node.nodeId,
                    label:
                      node.status === 'online'
                        ? node.name || node.nodeId
                        : `${node.name || node.nodeId} (${t.nodeOfflineTag})`,
                    disabled: node.status !== 'online',
                  })),
                ]}
              />
            ) : null}
          </div>
        </div>
        {showScopeNotice ? <Alert className="at-notice" type="warning" showIcon message={t.versionRequired} /> : null}
      </header>
      <div className="at-body">
        {TABS.map((key) => (
          <section
            key={key}
            id={`panel-${key}`}
            role="tabpanel"
            className="at-tab-panel"
            aria-label={t[TAB_LABEL_KEY[key]]}
            hidden={tab !== key}
          >
            {key === 'apis' ? (
              <ApiTab
                {...tabProps}
                active={tab === 'apis'}
                revision={revisions.apis}
                onOpenAi={() => setAiOpen(true)}
              />
            ) : key === 'scenarios' ? (
              <ScenariosTab
                {...tabProps}
                active={tab === 'scenarios'}
                revision={revisions.scenarios}
                onRunScenario={(scenarioIds, name) => setRunDialog({ open: true, preset: { scenarioIds, name } })}
              />
            ) : key === 'models' ? (
              <ModelsTab {...tabProps} active={tab === 'models'} revision={revisions.models} />
            ) : key === 'suites' ? (
              <SuitesTab
                {...tabProps}
                active={tab === 'suites'}
                revision={revisions.suites}
                onRunStarted={(runId) => {
                  setTab('runs');
                  setOpenRunId(runId);
                  afterWrite('runs');
                }}
              />
            ) : (
              <RunsTab
                {...tabProps}
                active={tab === 'runs'}
                revision={revisions.runs}
                openRunId={openRunId}
              />
            )}
          </section>
        ))}
      </div>
      <CloneDialog open={cloneOpen} onClose={() => setCloneOpen(false)} onDone={cloneDone} />
      <AiDialog
        open={aiOpen}
        mode="apis"
        onClose={() => setAiOpen(false)}
        onDone={() => {
          afterWrite('apis');
          setRevisions((current) => ({ ...current, apis: current.apis + 1 }));
        }}
        onNavigate={(target) => setTab(target)}
        onHandoffFailed={() => setAiOpen(true)}
      />
      <RunDialog
        open={runDialog.open}
        onClose={() => setRunDialog({ open: false })}
        presetItemIds={runDialog.preset?.itemIds}
        presetScenarioIds={runDialog.preset?.scenarioIds}
        presetName={runDialog.preset?.name}
        onStarted={(id) => {
          setRunDialog({ open: false });
          setTab('runs');
          setOpenRunId(id);
          afterWrite('runs');
        }}
      />
    </main>
  );
}

/** Shared clone guard for empty-state entries: writable current-version scope only. */
export function canOpenClone(): boolean {
  return canWriteLibrary() && computeScope() === 'current';
}

export async function runClone(
  fromVersionId: string,
  fromVersionName?: string,
): Promise<{ apis: number; tests: number; scenarios: number; models: number }> {
  const res = (await write('library/clone-from-version', { fromVersionId, fromVersionName })) as {
    apis?: number;
    tests?: number;
    scenarios?: number;
    models?: number;
  };
  return {
    apis: Number(res?.apis) || 0,
    tests: Number(res?.tests) || 0,
    scenarios: Number(res?.scenarios) || 0,
    models: Number(res?.models) || 0,
  };
}
