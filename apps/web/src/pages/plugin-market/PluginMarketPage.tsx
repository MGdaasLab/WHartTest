/**
 * 插件市场页（/app/plugin-market）：本地插件安装包上传、启停、回滚、卸载与双语界面。
 */
import { useCallback, useMemo, useState } from 'react';
import { CAP, Slot, ToastHost, useComposition, useTheme, useToasts } from '../../host';
import {
  describeError,
  pluginMarketApi,
  useDebouncedValue,
  useMarketList,
} from './PluginMarket.api';
import { BatchDialog, UninstallDialog } from './PluginMarket.batch-dialogs';
import {
  DisableDialog,
  InstallDialog,
  OfflineInstallDialog,
  RollbackDialog,
  type MarketDialog,
  type OfflineInstallPayload,
} from './PluginMarket.dialogs';
import { PluginDrawer } from './PluginMarket.drawer';
import { pluginMarketCaps } from './PluginMarket.caps';
import { marketCopy } from './PluginMarket.i18n';
import { pluginSetupOutcome, type PluginSetupOutcome } from './PluginMarket.setup';
import { BatchBar, MarketHead, MarketToolbar, PluginGrid } from './PluginMarket.parts';
import { ProjectOptInDialog } from './PluginMarket.project-optin';
import { MarketEmpty, MarketError, MarketSkeleton } from './PluginMarket.states';
import type {
  BatchAction,
  BatchResult,
  KindFilter,
  MarketPlugin,
  MarketView,
  PluginToggleDirection,
  Retention,
  SortBy,
} from './PluginMarket.types';
import './PluginMarket.css';
import './PluginMarket.drawer.css';
import { Button } from 'antd';


export function PluginMarketPage() {
  const { language } = useTheme();
  const t = marketCopy(language);

  const [view, setView] = useState<MarketView>('market');
  const [kind, setKind] = useState<KindFilter>('all');
  const [keyword, setKeyword] = useState('');
  const debouncedKeyword = useDebouncedValue(keyword.trim(), 280);
  const [sortBy, setSortBy] = useState<SortBy>('recommend');

  const market = useMarketList({ view, kind, keyword: debouncedKeyword, sortBy });
  const { items: patchedItems, data, loading, error, reload, patch, clearPatch, patches } = market;

  const { can } = useComposition();
  // 写入口各按操作级点显隐（PluginMarket.caps.ts）：安装 / 回滚、启停与配置、卸载互不隐含。
  const { canInstall, canEdit, canDelete, canBulk } = pluginMarketCaps(can);
  const canManageProjectPolicy = can(CAP.projectPolicy.manage);
  const { items: toasts, push, dismiss } = useToasts();

  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bulkMode, setBulkMode] = useState(false);
  const [drawerId, setDrawerId] = useState<string | null>(null);
  const [dialog, setDialog] = useState<MarketDialog | null>(null);
  /** 进行中的启停请求按 pluginId 分别记录：多张卡片可同时等待，互不覆盖彼此 loading。 */
  const [busyToggles, setBusyToggles] = useState<Record<string, PluginToggleDirection>>({});

  const notify = useCallback(
    (message: string, tone: 'success' | 'error' | 'warning' | 'info' = 'success') => push(message, tone),
    [push],
  );

  /** 启停/安装/卸载/回滚后通知宿主重新拉取 composition，侧栏菜单与扩展点同步。 */
  const refreshComposition = useCallback(() => {
    document.dispatchEvent(new Event('wh:pluginschange'));
  }, []);

  const patchList = useMemo(() => Object.values(patches), [patches]);
  const items = useMemo(() => {
    if (view === 'installed') return patchedItems.filter((item) => item.installed);
    if (view === 'updates') return patchedItems.filter((item) => item.hasUpdate);
    return patchedItems;
  }, [patchedItems, view]);

  const counts = data
    ? {
        ...data.counts,
        installed: Math.max(
          0,
          data.counts.installed - patchList.filter((entry) => entry.installed === false).length,
        ),
      }
    : { market: 0, installed: 0, updatable: 0, pending: 0 };

  const selectedItems = useMemo(
    () => items.filter((item) => selectedIds.includes(item.marketId)),
    [items, selectedIds],
  );
  const drawerItem = drawerId ? items.find((item) => item.marketId === drawerId) ?? null : null;
  const filtered = kind !== 'all' || debouncedKeyword.length > 0 || view !== 'market';
  /** 批量处理开关：进入只显示卡片复选与批量条，选择交给「全选当前」入口（WHTEST-1518：不默认全选，放大误操作面）；退出清空选择。 */
  const toggleBulkMode = () => {
    if (bulkMode) {
      setBulkMode(false);
      setSelectedIds([]);
    } else {
      setBulkMode(true);
    }
  };

  const closeDialog = useCallback(() => setDialog(null), []);

  const isProjectScopedPlugin = useCallback(
    (entry: Pick<MarketPlugin, 'pluginScope' | 'navPlacement'> | undefined) =>
      entry?.navPlacement?.scope === 'project' || entry?.pluginScope === 'project',
    [],
  );

  const promptProjectOptInIfNeeded = useCallback(
    (pluginId: string, pluginName: string, isProjectScoped: boolean) => {
      if (!isProjectScoped) return;
      if (canManageProjectPolicy) {
        setDialog({ kind: 'project-optin', pluginId, pluginName, initialAutoPrompt: true });
      } else {
        notify(
          language === 'en'
            ? `"${pluginName}" is a project-scoped plugin. Ask a project policy admin to enable it per project.`
            : `「${pluginName}」为项目级插件，需由项目策略管理员在「项目管理 › 编辑 › 插件管理」中按项目勾选启用。`,
          'info',
        );
      }
    },
    [canManageProjectPolicy, language, notify],
  );

  const setEnabled = async (item: MarketPlugin, next: boolean) => {
    setBusyToggles((current) => ({ ...current, [item.pluginId]: next ? 'enable' : 'disable' }));
    try {
      clearPatch(item.pluginId);
      if (next) {
        const enabledRes = await pluginMarketApi.enable(item.pluginId);
        const refreshed = await reload();
        refreshComposition();
        // WHTEST-904：依赖缺失 / 准备失败不再报成「已启用」的成功提示，按原因给结论与下一步。
        const setupOutcome = pluginSetupOutcome(enabledRes.setup, language);
        notify(
          setupOutcome.kind === 'provisioning'
            ? t.toasts.enabledWithSetup(item.name)
            : setupOutcome.kind === 'issue'
              ? t.toasts.enabledSetupIssue(item.name, setupOutcome.title, setupOutcome.hint)
              : t.toasts.enabled(item.name),
          setupOutcome.tone,
        );
        const freshItem = refreshed?.items.find((entry) => entry.pluginId === item.pluginId) ?? item;
        promptProjectOptInIfNeeded(freshItem.pluginId, freshItem.name, isProjectScopedPlugin(freshItem));
      } else {
        await pluginMarketApi.disable(item.pluginId);
        await reload();
        refreshComposition();
        notify(t.toasts.disabled(item.name), 'warning');
      }
    } catch (err) {
      notify(describeError(err, language), 'error');
    } finally {
      // 只清掉本次 pluginId；并行启停的其他卡片继续保留 loading。
      setBusyToggles((current) => {
        const next = { ...current };
        delete next[item.pluginId];
        return next;
      });
    }
  };

  const requestToggle = (item: MarketPlugin, next: boolean) => {
    if (!next && (item.interopConsumers ?? []).some((c) => c.enabled)) {
      setDialog({ kind: 'disable', item });
      return;
    }
    void setEnabled(item, next);
  };

  const runDisable = async (item: MarketPlugin) => {
    setBusyToggles((current) => ({ ...current, [item.pluginId]: 'disable' }));
    try {
      clearPatch(item.pluginId);
      await pluginMarketApi.disable(item.pluginId);
      await reload();
      refreshComposition();
      notify(t.toasts.disabled(item.name), 'warning');
    } finally {
      setBusyToggles((current) => {
        const next = { ...current };
        delete next[item.pluginId];
        return next;
      });
    }
  };

  const runInstall = async (item: MarketPlugin) => {
    clearPatch(item.pluginId);
    await pluginMarketApi.install(item);
    await reload();
    refreshComposition();
    notify(t.toasts.installed(item.name, item.version), 'success');
  };

  const runRollback = async (item: MarketPlugin, version: string) => {
    const result = await pluginMarketApi.rollback(item.pluginId, version);
    clearPatch(item.pluginId);
    await reload();
    refreshComposition();
    notify(t.toasts.rolledBack(item.name, result.rolledBackTo), 'warning');
  };

  const runUninstall = async (item: MarketPlugin, retention: Retention) => {
    await pluginMarketApi.uninstall(item.pluginId, retention);
    const payload = await reload();
    if (payload?.items.find((entry) => entry.pluginId === item.pluginId)?.installed) {
      patch(item.pluginId, {
        fromVersion: item.version,
        installed: false,
        enabled: false,
        status: 'not_installed',
        statusLabel: t.statusNames.not_installed,
      });
    }
    if (retention === 'purge' && drawerId === item.marketId) {
      setDrawerId(null);
    }
    refreshComposition();
    notify(t.toasts.uninstalled(item.name), 'warning');
  };

  const runOfflineInstall = async (payload: OfflineInstallPayload) => {
    const result = await pluginMarketApi.installOfflineFile(payload.file, {
      pluginId: payload.pluginId,
      version: payload.version,
    });
    let finalEnabled = result.enabled;
    // 安装即已启用的离线包没有 setup 结果可看，按「无需处理」提示。
    let setupOutcome: PluginSetupOutcome = pluginSetupOutcome(undefined, language);
    if (payload.autoEnable && !result.enabled) {
      try {
        const enabledRes = await pluginMarketApi.enable(result.pluginId);
        finalEnabled = true;
        setupOutcome = pluginSetupOutcome(enabledRes.setup, language);
      } catch (err) {
        clearPatch(result.pluginId);
        await reload();
        refreshComposition();
        notify(describeError(err, language), 'warning');
        return;
      }
    }
    clearPatch(result.pluginId);
    const refreshed = await reload();
    refreshComposition();
    const displayName = result.name || result.pluginId;
    notify(
      !finalEnabled
        ? t.toasts.offlineInstalledDisabled(displayName, result.version)
        : setupOutcome.kind === 'provisioning'
          ? t.toasts.offlineInstalledWithSetup(displayName, result.version)
          : setupOutcome.kind === 'issue'
            ? t.toasts.offlineInstalledSetupIssue(
                displayName,
                result.version,
                setupOutcome.title,
                setupOutcome.hint,
              )
            : t.toasts.offlineInstalledEnabled(displayName, result.version),
      finalEnabled ? setupOutcome.tone : 'warning',
    );
    if (finalEnabled) {
      const freshItem = refreshed?.items.find((entry) => entry.pluginId === result.pluginId);
      if (freshItem && isProjectScopedPlugin(freshItem)) {
        promptProjectOptInIfNeeded(freshItem.pluginId, freshItem.name, true);
      }
    }
  };

  const runBatch = async (action: BatchAction, targets: MarketPlugin[], retention: Retention) => {
    const result: BatchResult = await pluginMarketApi.batch(
      action,
      targets.map((item) => item.pluginId),
      retention,
    );
    targets.forEach((item) => clearPatch(item.pluginId));
    const payload = await reload();
    if (action === 'uninstall') {
      const processedSet = new Set(result.processed);
      targets
        .filter(
          (item) =>
            processedSet.has(item.pluginId) &&
            payload?.items.find((entry) => entry.pluginId === item.pluginId)?.installed,
        )
        .forEach((item) =>
          patch(item.pluginId, {
            fromVersion: item.version,
            installed: false,
            enabled: false,
            status: 'not_installed',
            statusLabel: t.statusNames.not_installed,
          }),
        );
    }
    setSelectedIds([]);
    refreshComposition();
    const failed = result.failed ?? [];
    if (failed.length > 0) {
      notify(
        t.toasts.batchPartial(action, result.count, failed.length, failed[0]?.reason),
        result.count > 0 ? 'warning' : 'error',
      );
      return;
    }
    notify(t.toasts.batchDone(action, result.count), action === 'uninstall' ? 'warning' : 'success');
  };

  const toggleSelection = (item: MarketPlugin, next: boolean) => {
    setSelectedIds((prev) => (next ? [...prev, item.marketId] : prev.filter((id) => id !== item.marketId)));
  };

  /** 「全选当前」只作用于当前筛选结果（WHTEST-1028/1489 恢复既有批量能力）；再点一次取消当前可见项。 */
  const allSelected = items.length > 0 && items.every((item) => selectedIds.includes(item.marketId));
  const toggleAll = () => {
    if (allSelected) {
      const visible = new Set(items.map((item) => item.marketId));
      setSelectedIds((prev) => prev.filter((id) => !visible.has(id)));
    } else {
      setSelectedIds(items.map((item) => item.marketId));
    }
  };

  const changeView = (next: MarketView) => {
    setView(next);
    setSelectedIds([]);
  };
  const changeKind = (next: KindFilter) => {
    setKind(next);
    setSelectedIds([]);
  };

  const openBatch = (action: BatchAction) => {
    const targets =
      action === 'uninstall'
        ? selectedItems.filter((item) => item.installed && item.canUninstall !== false)
        : selectedItems.filter((item) => item.installed);
    if (targets.length === 0) {
      notify(
        action === 'uninstall' ? t.toasts.noneSelectedUninstallable : t.toasts.noneSelectedInstalled,
        'info',
      );
      return;
    }
    setDialog({ kind: 'batch', action, items: targets });
  };

  const emptyCopy =
    view === 'updates'
      ? { title: t.empty.updatesTitle, description: t.empty.updatesDesc }
      : view === 'installed'
        ? { title: t.empty.installedTitle, description: t.empty.installedDesc }
        : { title: t.empty.marketTitle, description: t.empty.marketDesc };

  const resetFilters = () => {
    setView('market');
    setKind('all');
    setKeyword('');
    setSortBy('recommend');
    setSelectedIds([]);
  };

  return (
    <div className="page page-plugins" data-page="plugin-market">
      <MarketHead
        canInstall={canInstall}
        canBulk={canBulk}
        refreshing={loading}
        onRefresh={() => void reload()}
        onInstallOffline={() => setDialog({ kind: 'offline' })}
        bulkMode={bulkMode}
        onToggleBulk={toggleBulkMode}
      />

      <MarketToolbar
        view={view}
        kind={kind}
        keyword={keyword}
        sortBy={sortBy}
        total={items.length}
        counts={counts}
        bulkMode={bulkMode}
        canBulk={canBulk}
        allSelected={allSelected}
        onToggleAll={toggleAll}
        onView={changeView}
        onKind={changeKind}
        onKeyword={setKeyword}
        onSort={setSortBy}
      />

      {error ? <MarketError message={error} onRetry={() => void reload()} /> : null}

      {bulkMode && selectedItems.length > 0 && canBulk ? (
        <BatchBar
          items={selectedItems}
          canEdit={canEdit}
          canDelete={canDelete}
          onAction={openBatch}
          onClear={() => setSelectedIds([])}
        />
      ) : null}

      {loading && !data ? (
        <section className="pmk-panel" aria-label={t.pageTitle}>
          <MarketSkeleton />
        </section>
      ) : null}

      {data && items.length === 0 && !loading && !error ? (
        <section className="pmk-panel" aria-label={t.pageTitle}>
          <MarketEmpty
            filtered={filtered}
            onReset={resetFilters}
            title={emptyCopy.title}
            description={emptyCopy.description}
            action={
              canInstall ? (
                <Button className="btn btn-sm btn-primary" htmlType="button" onClick={() => setDialog({ kind: 'offline' })} type="primary" size="small">
                  {t.installFromFile}
                </Button>
              ) : undefined
            }
          />
        </section>
      ) : null}

      {items.length > 0 ? (
        <section className="pmk-body" aria-label={t.pageTitle} aria-busy={loading}>
          <PluginGrid
            items={items}
            selectedIds={selectedIds}
            busyByPlugin={busyToggles}
            canInstall={canInstall}
            canEdit={canEdit}
            canBulk={canBulk}
            bulkMode={bulkMode}
            onOpen={(item) => setDrawerId(item.marketId)}
            onSelect={toggleSelection}
            onToggle={(item, next) => requestToggle(item, next)}
            onInstall={(item) => setDialog({ kind: 'install', item })}
          />
        </section>
      ) : null}

      {/* 页面级插件扩展区：插件可向「插件市场」页追加页签 / 区块 */}
      <Slot id="page.tab" contextData={{ page: 'plugin-market' }} />

      {drawerItem ? (
        <PluginDrawer
          item={drawerItem}
          canInstall={canInstall}
          canEdit={canEdit}
          canDelete={canDelete}
          canManageProjectPolicy={canManageProjectPolicy}
          busy={busyToggles[drawerItem.pluginId] !== undefined}
          escapeEnabled={!dialog}
          onClose={() => setDrawerId(null)}
          onToggle={(next) => requestToggle(drawerItem, next)}
          onInstall={() => setDialog({ kind: 'install', item: drawerItem })}
          onUninstall={() => setDialog({ kind: 'uninstall', item: drawerItem })}
          onRollback={(version) => setDialog({ kind: 'rollback', item: drawerItem, version })}
          onConfigureProjects={() =>
            setDialog({
              kind: 'project-optin',
              pluginId: drawerItem.pluginId,
              pluginName: drawerItem.name,
              initialAutoPrompt: false,
            })
          }
        />
      ) : null}

      {dialog?.kind === 'offline' ? (
        <OfflineInstallDialog onClose={closeDialog} onConfirm={runOfflineInstall} />
      ) : null}
      {dialog?.kind === 'install' ? (
        <InstallDialog item={dialog.item} onClose={closeDialog} onConfirm={() => runInstall(dialog.item)} />
      ) : null}
      {dialog?.kind === 'disable' ? (
        <DisableDialog item={dialog.item} onClose={closeDialog} onConfirm={() => runDisable(dialog.item)} />
      ) : null}
      {dialog?.kind === 'rollback' ? (
        <RollbackDialog
          item={dialog.item}
          version={dialog.version}
          onClose={closeDialog}
          onConfirm={() => runRollback(dialog.item, dialog.version)}
        />
      ) : null}
      {dialog?.kind === 'uninstall' ? (
        <UninstallDialog
          item={dialog.item}
          onClose={closeDialog}
          onConfirm={(retention) => runUninstall(dialog.item, retention)}
        />
      ) : null}
      {dialog?.kind === 'batch' ? (
        <BatchDialog
          action={dialog.action}
          items={dialog.items}
          onClose={closeDialog}
          onConfirm={(retention) => runBatch(dialog.action, dialog.items, retention)}
        />
      ) : null}
      {dialog?.kind === 'project-optin' ? (
        <ProjectOptInDialog
          pluginId={dialog.pluginId}
          pluginName={dialog.pluginName}
          initialAutoPrompt={dialog.initialAutoPrompt}
          onClose={closeDialog}
          onApplied={(message) => {
            refreshComposition();
            notify(message, 'success');
          }}
        />
      ) : null}
      <ToastHost items={toasts} onDismiss={dismiss} />
    </div>
  );
}
