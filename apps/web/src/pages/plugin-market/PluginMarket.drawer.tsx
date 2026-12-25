/** 插件详情抽屉：头部状态、扩展分栏、页脚操作。 */
import React, { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useTheme } from "../../host/ThemeProvider";
import { APP_BASE, navigate } from "../../router";
import { describeError, pluginMarketApi } from "./PluginMarket.api";
import { marketCopy } from "./PluginMarket.i18n";
import { InteropApisPane } from "./PluginMarket.interop";
import { DepsPane, PermissionsPane, VersionsPane } from "./PluginMarket.panes";
import { PluginPlacementView } from "./PluginMarket.placement";
import { DrawerResizer, useDrawerResize, useEscapeKey } from "../../host";
import {
  kindLabel,
  monogram,
  resolvePluginStatus,
  statusColor,
  statusTone,
  tintOf,
  trustLabel,
  type DetailBundle,
  type DetailTab,
  type MarketPlugin,
} from "./PluginMarket.types";
import { KV, Note, Section, TagList } from "./PluginMarket.ui";
import { Button, Segmented, Switch, Tag } from "antd";
import { Download, X } from "lucide-react";
import { AppIcon } from "../../components/icon";

export interface PluginDrawerProps {
  item: MarketPlugin;
  /** 安装 / 回滚按 plugin.install 显隐。 */
  canInstall: boolean;
  /** 启停与「用 AI 修改」/ 导出按 plugin.edit 显隐。 */
  canEdit: boolean;
  /** 卸载按 plugin.delete 显隐。 */
  canDelete: boolean;
  canManageProjectPolicy?: boolean;
  busy: boolean;
  escapeEnabled?: boolean;
  onClose: () => void;
  onToggle: (next: boolean) => void;
  onInstall: () => void;
  onUninstall: () => void;
  onRollback: (version: string) => void;
  onConfigureProjects?: () => void;
}

export function PluginDrawer({
  item,
  canInstall,
  canEdit,
  canDelete,
  canManageProjectPolicy = false,
  busy,
  escapeEnabled = true,
  onClose,
  onToggle,
  onInstall,
  onUninstall,
  onRollback,
  onConfigureProjects,
}: PluginDrawerProps) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const [tab, setTab] = useState<DetailTab>("overview");
  const [bundle, setBundle] = useState<DetailBundle | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEscapeKey(onClose, escapeEnabled);
  const drawerResize = useDrawerResize({
    defaultWidth: 560,
    minWidth: 400,
    storageKey: "wharttest.drawerWidth.pluginMarket.v1",
  });

  // 插件或版本变化（升级/回滚后）时重新拉取详情；启停只影响头部状态，不必重拉。
  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    pluginMarketApi
      .detailBundle(item)
      .then((next) => {
        if (alive) setBundle(next);
      })
      .catch((err) => {
        if (alive) setError(describeError(err, language));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [item.pluginId, item.version, attempt, language]);

  const detail = bundle?.detail;
  const isCore = detail?.kind === "core";
  const isBundled = Boolean(item.bundled || detail?.bundled);
  const canUninstall =
    !isCore &&
    !isBundled &&
    item.canUninstall !== false &&
    detail?.canUninstall !== false;
  const entryPath = item.entry || detail?.overview.entry || null;
  const effectiveScope =
    bundle?.placement?.effective.scope ??
    detail?.pluginScope ??
    item.pluginScope ??
    "platform";
  const scopeTagText =
    effectiveScope === "project"
      ? language === "en"
        ? "Project layer"
        : "项目层"
      : language === "en"
        ? "Platform layer"
        : "平台层";
  const statusCode = resolvePluginStatus(item);
  const overviewNotes =
    item.notes.length > 0 ? item.notes : (detail?.overview.notes ?? []);
  const showOpenPage =
    item.installed &&
    item.enabled &&
    Boolean(entryPath) &&
    effectiveScope === "platform";
  const showConfigureProjects =
    item.installed &&
    item.enabled &&
    effectiveScope === "project" &&
    canManageProjectPolicy &&
    Boolean(onConfigureProjects);
  const showInstall = canInstall && !item.installed;
  /** 操作条只在真有内容时渲染：只读用户看已停用 / 无页面入口的插件时，不留一条空带。 */
  const hasActions =
    (item.installed && canEdit) ||
    showOpenPage ||
    showConfigureProjects ||
    showInstall;

  const tabs: Array<{ id: DetailTab; label: string }> = [
    { id: "overview", label: t.drawer.tabs.overview },
    { id: "versions", label: t.drawer.tabs.versions },
    { id: "permissions", label: t.drawer.tabs.permissions },
    { id: "apis", label: t.drawer.tabs.apis },
    { id: "deps", label: t.drawer.tabs.deps },
  ];

  const openPluginRoute = () => {
    if (!entryPath) return;
    const clean = entryPath.startsWith("/") ? entryPath : `/${entryPath}`;
    const full =
      clean === APP_BASE || clean.startsWith(`${APP_BASE}/`)
        ? clean
        : `${APP_BASE}${clean}`;
    onClose();
    navigate(full);
  };

  return createPortal(
    <div
      className="drawer-backdrop open"
      role="presentation"
      onClick={(event) => {
        if (
          event.target === event.currentTarget &&
          !drawerResize.shouldIgnoreBackdropClick()
        )
          onClose();
      }}
    >
      <aside
        className={
          drawerResize.resizing
            ? "drawer pmk-drawer is-resizing"
            : "drawer pmk-drawer"
        }
        style={drawerResize.drawerStyle}
        role="dialog"
        aria-modal="true"
        aria-label={t.drawer.detailAria(item.name)}
      >
        <div className="pmk-drawer-top">
          <span
            className={`pmk-drawer-icon ${tintOf(item.marketId)}`}
            aria-hidden="true"
          >
            {monogram(item.name)}
          </span>
          <div className="pmk-drawer-copy">
            <div className="pmk-drawer-title">
              <span className="pmk-drawer-name">{item.name}</span>
              <Tag color={statusColor(statusCode)} className={`tag tag--${statusTone(statusCode)}`}>
                {t.statusNames[statusCode] || item.statusLabel}
              </Tag>
            </div>
            <div className="pmk-drawer-meta">
              <span className="pmk-mono">{item.pluginId}</span>
              <span>· v{item.installed ? item.version : item.latest}</span>
              <span>· {trustLabel(item.trust, language)}</span>
              <span>· {kindLabel(detail?.kind ?? item.kind, language)}</span>
              {!isCore ? <span>· {scopeTagText}</span> : null}
            </div>
          </div>
          <Button
            htmlType="button"
            onClick={onClose}
            aria-label={t.close}
            variant="text"
            color="default"
          >
            <AppIcon icon={X} size={16} />
          </Button>
        </div>

        {hasActions ? (
          <div className="pmk-drawer-actions">
            {item.installed && canEdit ? (
              <div className="pmk-drawer-status">
                <Switch
                  checked={item.enabled}
                  aria-label={
                    item.enabled ? t.drawer.disableBtn : t.drawer.enableBtn
                  }
                  disabled={busy}
                  onChange={(checked) => onToggle(checked)}
                />
              </div>
            ) : null}
            <div className="pmk-drawer-cta">
              {item.installed &&
              item.enabled &&
              entryPath &&
              effectiveScope === "platform" ? (
                <Button
                  className="btn btn-primary"
                  htmlType="button"
                  onClick={openPluginRoute}
                  type="primary"
                >
                  {t.drawer.openPage}
                </Button>
              ) : null}
              {item.installed &&
              item.enabled &&
              effectiveScope === "project" &&
              canManageProjectPolicy &&
              onConfigureProjects ? (
                <Button
                  className="btn btn-primary"
                  htmlType="button"
                  onClick={onConfigureProjects}
                  type="primary"
                >
                  {language === "en" ? "Assign Projects" : "配置生效项目"}
                </Button>
              ) : null}
              {canInstall && !item.installed ? (
                <Button
                  className="btn btn-primary"
                  htmlType="button"
                  onClick={onInstall}
                  disabled={busy}
                  type="primary"
                >
                  {t.drawer.installAndEnable}
                </Button>
              ) : null}
              {canEdit &&
              item.installed &&
              item.localPackage &&
              !isCore &&
              !isBundled ? (
                <>
                  <Button
                    className="btn btn-sm"
                    htmlType="button"
                    disabled={busy}
                    onClick={() => {
                      onClose();
                      navigate(
                        `${APP_BASE}/chat?pluginBuilder=1&pluginId=${encodeURIComponent(item.pluginId)}`,
                      );
                    }}
                  >
                    {language === "en" ? "Edit with AI" : "用 AI 修改"}
                  </Button>
                  <Button
                    className="btn btn-sm"
                    htmlType="button"
                    disabled={busy}
                    onClick={() => {
                      void pluginMarketApi.exportZip(
                        item.pluginId,
                        `${item.pluginId}-${item.version}.zip`,
                      );
                    }}
                  >
                    <Download size={15} />{" "}
                    {language === "en" ? "Export .zip" : "导出 .zip"}
                  </Button>
                </>
              ) : null}
            </div>
          </div>
        ) : null}

        <div className="pmk-drawer-tabbar">
          <Segmented<DetailTab>
            className="pmk-drawer-tabs"
            aria-label={t.drawer.tabsAria}
            value={tab}
            onChange={setTab}
            options={tabs.map((entry) => ({
              value: entry.id,
              label: entry.label,
            }))}
          />
        </div>

        <div className="pmk-drawer-body">
          {loading ? (
            <div className="pmk-drawer-loading" aria-busy="true">
              <span className="skeleton pmk-skeleton-line" />
              <span className="skeleton pmk-skeleton-line" />
              <span className="skeleton pmk-skeleton-line pmk-skeleton-line--short" />
            </div>
          ) : null}
          {error ? (
            <div className="callout callout--danger pmk-callout">
              <div>
                <b>{t.drawer.loadFailed}</b>
                <div className="pmk-callout-text">{error}</div>
              </div>
              <Button
                className="btn btn-sm"
                htmlType="button"
                onClick={() => setAttempt((n) => n + 1)}
              >
                {t.retry}
              </Button>
            </div>
          ) : null}
          {!loading && !error && detail ? (
            <>
              {tab === "overview" ? (
                <>
                  <Section title={t.drawer.summary}>
                    <p className="pmk-desc">{item.desc}</p>
                    {overviewNotes.length > 0 ? (
                      <ul className="pmk-notes">
                        {overviewNotes.map((note) => (
                          <li key={note}>{note}</li>
                        ))}
                      </ul>
                    ) : null}
                  </Section>
                  <Section title={t.drawer.contributions}>
                    <TagList
                      values={detail.overview.contributions}
                      empty={t.drawer.noContributions}
                    />
                  </Section>
                  {item.installed && !isCore && bundle?.placement ? (
                    <PluginPlacementView
                      pluginId={detail.pluginId}
                      pluginName={item.name}
                      placement={bundle.placement}
                      language={language}
                    />
                  ) : null}
                  <Section title={t.drawer.basicInfo}>
                    <KV
                      rows={(
                        [
                          item.scope && item.scope !== detail.pluginId
                            ? [
                                t.drawer.packageId,
                                <span className="pmk-mono">{item.scope}</span>,
                              ]
                            : null,
                          [
                            t.drawer.pluginId,
                            <span className="pmk-mono">{detail.pluginId}</span>,
                          ],
                          [
                            t.drawer.type,
                            `${kindLabel(detail.kind, language)} · ${trustLabel(detail.tier, language)}`,
                          ],
                          [
                            t.drawer.distribution,
                            detail.distribution === "binary"
                              ? t.drawer.binaryDist
                              : t.drawer.sourceDist,
                          ],
                          [
                            t.drawer.signature,
                            isBundled
                              ? t.drawer.bundledOriginLabel
                              : item.unsigned
                                ? t.drawer.unsignedSig
                                : item.localPackage
                                  ? t.drawer.localPackageLabel
                                  : t.drawer.verifiedSig,
                          ],
                          [
                            t.drawer.dataClass,
                            `${detail.overview.dataClass} · ${detail.overview.retention}`,
                          ],
                          [
                            t.drawer.moduleEntry,
                            entryPath ? (
                              <span className="pmk-mono">{entryPath}</span>
                            ) : (
                              t.drawer.noEntry
                            ),
                          ],
                        ] as Array<[string, React.ReactNode] | null>
                      ).filter(
                        (row): row is [string, React.ReactNode] => row !== null,
                      )}
                    />
                  </Section>
                  {!canUninstall ? (
                    <Note tone="info">
                      {isCore
                        ? t.drawer.coreProtectedNote
                        : t.drawer.bundledProtectedNote}
                    </Note>
                  ) : canDelete ? (
                    <div className="pmk-danger-zone">
                      <div className="pmk-danger-copy">
                        <b>{t.drawer.uninstallTitle}</b>
                      </div>
                      <Button
                        className="btn btn-sm btn-danger"
                        htmlType="button"
                        disabled={!item.installed || busy}
                        onClick={onUninstall}
                        danger
                      >
                        {t.drawer.uninstallBtn}
                      </Button>
                    </div>
                  ) : null}
                </>
              ) : null}
              {tab === "versions" ? (
                <VersionsPane
                  item={item}
                  detail={detail}
                  entitlement={bundle?.entitlement ?? null}
                  seats={bundle?.seats ?? null}
                  usage={bundle?.usage ?? null}
                  canInstall={canInstall}
                  busy={busy}
                  onRollback={onRollback}
                />
              ) : null}
              {tab === "permissions" ? (
                <PermissionsPane detail={detail} />
              ) : null}
              {tab === "apis" ? <InteropApisPane detail={detail} /> : null}
              {tab === "deps" ? (
                <DepsPane
                  detail={detail}
                  diagnostics={bundle?.diagnostics ?? null}
                />
              ) : null}
            </>
          ) : null}
        </div>

        <div className="pmk-drawer-foot">
          <span className="pmk-drawer-foot-note">
            {!canInstall && !canEdit && !canDelete
              ? t.drawer.footReadonlyHint
              : ""}
          </span>
          <Button htmlType="button" onClick={onClose} color="default">
            {t.close}
          </Button>
        </div>
        <DrawerResizer resize={drawerResize} />
      </aside>
    </div>,
    document.body,
  );
}
