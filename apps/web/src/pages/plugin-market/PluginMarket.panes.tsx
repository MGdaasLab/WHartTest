/** 抽屉的「版本与许可 / 权限与能力 / 依赖与诊断」三个分栏。 */
import React from 'react';
import { useTheme } from '../../host/ThemeProvider';
import { marketCopy } from './PluginMarket.i18n';
import {
  formatEpoch,
  kindLabel,
  trustLabel,
  type MarketPlugin,
  type PluginDetail,
  type PluginDiagnostics,
  type PluginEntitlement,
  type PluginSeats,
  type PluginUsage,
} from './PluginMarket.types';
import { KV, Note, Section, TagList } from './PluginMarket.ui';
import { Button, Tag } from 'antd';


export function VersionsPane({
  item,
  detail,
  entitlement,
  seats,
  usage,
  canInstall,
  busy,
  onRollback,
}: {
  item: MarketPlugin;
  detail: PluginDetail;
  entitlement: PluginEntitlement | null;
  seats: PluginSeats | null;
  usage: PluginUsage | null;
  /** 回滚按 plugin.install 显隐。 */
  canInstall: boolean;
  busy: boolean;
  onRollback: (version: string) => void;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  const snapshots = detail.versions.snapshots;
  const rollbackable = item.installed && !item.bundled && !detail.bundled && snapshots.length > 1;
  const seatUsed = seats?.used ?? entitlement?.seatsUsed ?? 0;
  const seatTotal = seats?.total ?? entitlement?.seatsTotal ?? 0;
  const seatPercent = seatTotal > 0 ? Math.min(100, Math.round((seatUsed / seatTotal) * 100)) : 0;

  return (
    <>
      <Section title={t.panes.versionTitle}>
        <div className="pmk-version-row is-current">
          <span className="pmk-version-no">v{detail.versions.current}</span>
          <div className="pmk-version-main">
            <div className="pmk-version-meta">{t.panes.currentVersionMeta(snapshots.length)}</div>
          </div>
          <Tag color="success" className="tag tag--success">{t.panes.currentTag}</Tag>
        </div>
        {snapshots
          .filter((version) => version !== detail.versions.current)
          .map((version) => (
            <div className="pmk-version-row" key={version}>
              <span className="pmk-version-no">v{version}</span>
              <div className="pmk-version-main">
                <div className="pmk-version-meta">{t.panes.snapshotMeta}</div>
              </div>
              {canInstall ? (
                <Button
                  className="btn btn-sm"
                  htmlType="button"
                  disabled={!rollbackable || busy}
                  onClick={() => onRollback(version)}
                 size="small">
                  {t.panes.rollbackBtn}
                </Button>
              ) : null}
            </div>
          ))}
      </Section>

      <Section title={t.panes.compatibility}>
        <KV
          rows={[
            [t.panes.kernel, detail.versions.compatibilityMatrix.kernel],
            [t.panes.protocol, detail.versions.compatibilityMatrix.protocol],
            [t.panes.python, detail.versions.compatibilityMatrix.python],
          ]}
        />
      </Section>

      <Section title={t.panes.licenseAndSeats}>
        {entitlement?.free ? (
          <KV
            rows={[
              [t.panes.license, t.panes.communityFree],
              [t.panes.status, entitlement.state],
            ]}
          />
        ) : entitlement ? (
          <KV
            rows={[
              [t.panes.sku, entitlement.sku || '—'],
              [t.panes.status, entitlement.state],
              [t.panes.seatMode, entitlement.seatMode || '—'],
              [t.panes.readOnly, entitlement.readOnly ? t.panes.yes : t.panes.no],
              [
                t.panes.upgradeAllowed,
                entitlement.upgradeAllowed ? t.panes.allowed : t.panes.maintenanceExpired,
              ],
              [t.panes.gracePeriod, t.panes.days(entitlement.graceRemainingDays ?? 0)],
              [t.panes.features, (entitlement.features ?? []).join(' · ') || '—'],
            ]}
          />
        ) : (
          <div className="pmk-muted">{t.panes.noLicenseInfo}</div>
        )}
        {seatTotal > 0 ? (
          <>
            <div className="pmk-seat-overview">
              <span>{t.panes.seatsAssigned(seatUsed, seatTotal)}</span>
              <span className="progress pmk-seat-progress" aria-hidden="true">
                <i style={{ width: `${seatPercent}%` }} />
              </span>
            </div>
            <div className="pmk-seat-list">
              {(seats?.seats ?? []).map((seat) => (
                <div className="pmk-seat-row" key={`${seat.tenantId}-${seat.userId}`}>
                  <span className="pmk-mono">{seat.userId}</span>
                  <span className="pmk-muted">{seat.status}</span>
                  <span className="pmk-muted">{formatEpoch(seat.assignedAt)}</span>
                </div>
              ))}
              {(seats?.seats ?? []).length === 0 ? (
                <div className="pmk-muted">{t.panes.noSeatsAssigned}</div>
              ) : null}
            </div>
          </>
        ) : null}
      </Section>

      <Section title={t.panes.recentUsage}>
        {(usage?.events ?? []).length === 0 ? (
          <div className="pmk-muted">{t.panes.noUsageEvents}</div>
        ) : (
          <ul className="pmk-timeline">
            {(usage?.events ?? [])
              .slice(-6)
              .reverse()
              .map((event, index) => (
                <li className="pmk-tl-item" key={`${event.event}-${event.at}-${index}`}>
                  <b>{event.event}</b>
                  <span className="pmk-mono">{event.userId}</span>
                  <span className="pmk-tl-time">{formatEpoch(event.at)}</span>
                </li>
              ))}
          </ul>
        )}
      </Section>
    </>
  );
}

export function PermissionsPane({ detail }: { detail: PluginDetail }) {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <>
      <Section title={t.panes.rbacPerms}>
        <TagList values={detail.permissions.rbacPermissions} empty={t.panes.noRbacPerms} />
        {detail.kind !== 'core' &&
        detail.tier !== 'T2' &&
        detail.permissions.rbacPermissions.length === 0 ? (
          <Note tone="warning">{t.panes.routePermMissingWarn}</Note>
        ) : null}
      </Section>
      <Section title={t.panes.capabilities}>
        <TagList values={detail.permissions.capabilities} empty={t.panes.noCapabilities} />
        {detail.permissions.capabilities.includes('data:store:shared') ? (
          <Note tone="warning">{t.panes.dataSharingNote}</Note>
        ) : null}
      </Section>
      <Section title={t.panes.networkQuotas}>
        <KV
          rows={[
            [t.panes.networkPolicy, detail.permissions.networkPolicy],
            ...Object.entries(detail.permissions.quotas).map(
              ([key, value]) => [key, value] as [string, React.ReactNode],
            ),
          ]}
        />
      </Section>
    </>
  );
}

export function DepsPane({
  detail,
  diagnostics,
}: {
  detail: PluginDetail;
  diagnostics: PluginDiagnostics | null;
}) {
  const { language } = useTheme();
  const t = marketCopy(language);
  return (
    <>
      <Section title={t.panes.serviceDeps}>
        <KV
          rows={[
            [t.panes.injectDeps, detail.dependencies.inject.join(' · ') || t.panes.none],
            [t.panes.provideServices, detail.dependencies.provides.join(' · ') || t.panes.none],
            [t.drawer.type, `${kindLabel(detail.kind, language)} · ${trustLabel(detail.tier, language)}`],
          ]}
        />
      </Section>
      <Section title={t.panes.referencedObjects}>
        {detail.dependencies.referencedObjects.length === 0 ? (
          <div className="pmk-muted">{t.dialogs.noDependents}</div>
        ) : (
          detail.dependencies.referencedObjects.map((ref) => (
            <div className="pmk-dep" key={ref.name}>
              <b>{ref.name}</b>
              <span>{ref.meta}</span>
            </div>
          ))
        )}
      </Section>
      <Section title={t.panes.diagnostics}>
        <KV
          rows={[
            [t.panes.runState, diagnostics?.state ?? t.panes.unknown],
            [
              t.panes.compatStatus,
              diagnostics ? (diagnostics.compatible ? t.panes.compatPass : t.panes.compatFail) : t.panes.unknown,
            ],
            [t.panes.missingServices, diagnostics?.missingServices.join(' · ') || t.panes.none],
            [
              t.panes.missingExports,
              diagnostics?.missingExports?.length
                ? diagnostics.missingExports
                    .map(
                      (m) =>
                        `${m.pluginId}:${m.export} (${t.interop.statusLabels[m.status] || m.status})`,
                    )
                    .join(' · ')
                : t.panes.none,
            ],
            [t.panes.serviceProviders, String(Object.keys(diagnostics?.serviceProviders ?? {}).length)],
            [t.panes.diagnosticReason, diagnostics?.reason || '—'],
          ]}
        />
        {diagnostics?.logs.length ? (
          <ul className="pmk-notes">
            {diagnostics.logs.map((log) => (
              <li key={log}>{log}</li>
            ))}
          </ul>
        ) : null}
      </Section>
    </>
  );
}
