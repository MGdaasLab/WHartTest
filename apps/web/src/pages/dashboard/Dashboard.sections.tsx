import type React from "react";
import { AnimatedNumber } from "../../host/AnimatedNumber";
import { useTheme } from "../../host/ThemeProvider";
import { EmptyData } from "../../components/empty";
import { formatCompactCount, formatFullTimestamp, formatShortTimestamp } from "../../lib/format";
import { formatChatSessionTime, groupChatSessions } from "../chat/chatTime";
import { projectPath } from "../../projectRouteMeta";
import { navigate } from "../../router";
import { ROUTE_BY_ID } from "../../routes";
import { DonutChart } from "./Dashboard.charts";
import type { DashboardCopy } from "./Dashboard.copy";
import { todayIsoDay } from "./DashboardDateRange";
import { BadgeIcon } from "./Dashboard.icons";
import {
  SOURCE_BAR_BG,
  SOURCE_COLOR,
  type DashboardOverview,
  type IconId,
  type ToolSourceKind,
} from "./Dashboard.types";
import { Button, Card, Tag } from "antd";
import { AppIcon } from "../../components/icon";
import { ChevronRight, FileText } from "lucide-react";

export interface DashboardKpiCardSpec {
  metric: string;
  badgeId: IconId;
  tone: string;
  alert: { text: string; tone: "is-danger" | "is-warning" } | null;
  label: string;
  valueTitle?: string;
  valueClass: string;
  valueNode: React.ReactNode;
  meta: string;
  path: string | null;
}

export interface DashboardModuleTileSpec {
  key: string;
  icon: IconId;
  tone: string;
  label: string;
  ready: number;
  total: number;
  ratioText: string | null;
  unit: string;
  pct: number;
  color: string;
  path: string;
  canOpen: boolean;
}

export function buildDashboardKpiCards(
  data: DashboardOverview,
  copy: DashboardCopy,
  caps: {
    canModels: boolean;
    canChat: boolean;
    canNodes: boolean;
    canNotifications: boolean;
    canOplogs: boolean;
    canProjects: boolean;
  },
): DashboardKpiCardSpec[] {
  const list: DashboardKpiCardSpec[] = [
    {
      metric: "tokens",
      badgeId: "tokens",
      tone: "is-blue",
      alert: null,
      label: copy.kpiTokenTotal,
      valueTitle: data.tokens.total.toLocaleString(),
      valueClass: "ap-kpi-value",
      valueNode: (
        <AnimatedNumber value={data.tokens.total} format={formatCompactCount} />
      ),
      meta: copy.kpiTokenMeta(
        data.tokens.cacheHitRate.toFixed(1),
        formatCompactCount(data.tokens.avgTokensPerCall),
      ),
      path: caps.canModels ? ROUTE_BY_ID["settings-models"].path : null,
    },
    {
      metric: "aiCalls",
      badgeId: "aiCalls",
      tone: "is-cyan",
      alert: null,
      label: copy.kpiAiCalls,
      valueTitle: data.ai.totalCalls.toLocaleString(),
      valueClass: "ap-kpi-value",
      valueNode: (
        <AnimatedNumber
          value={data.ai.totalCalls}
          format={formatCompactCount}
        />
      ),
      meta: copy.kpiAiSub(
        data.ai.chatCalls,
        data.ai.summaryCalls,
        data.ai.sessions,
      ),
      path: caps.canChat ? ROUTE_BY_ID["langgraph-chat"].path : null,
    },
    {
      metric: "toolCalls",
      badgeId: "toolCalls",
      tone: "is-orange",
      alert: null,
      label: copy.kpiToolCalls,
      valueTitle: data.toolCalls.total.toLocaleString(),
      valueClass: "ap-kpi-value",
      valueNode: (
        <AnimatedNumber
          value={data.toolCalls.total}
          format={formatCompactCount}
        />
      ),
      meta: copy.kpiToolSub(
        data.tools.total,
        data.toolCalls.activeTools,
        data.toolCalls.approvalRulesCount,
      ),
      path: ROUTE_BY_ID["settings-approvals"].path,
    },
  ];
  if (data.nodes) {
    list.push({
      metric: "nodes",
      badgeId: "nodes",
      tone:
        data.nodes.online > 0
          ? "is-green"
          : data.nodes.total > 0
            ? "is-orange"
            : "is-neutral",
      alert:
        data.nodes.offline > 0
          ? {
              text: copy.kpiNodesOfflinePill(data.nodes.offline),
              tone: "is-warning",
            }
          : null,
      label: copy.kpiNodes,
      valueTitle: `${data.nodes.online} / ${data.nodes.total}`,
      valueClass: "ap-kpi-value ap-kpi-value--dual",
      valueNode: (
        <>
          <AnimatedNumber value={data.nodes.online} />
          <span className="ap-kpi-slash">/</span>
          <AnimatedNumber value={data.nodes.total} />
        </>
      ),
      meta:
        data.nodes.total > 0
          ? copy.kpiNodesSub(
              data.nodes.public,
              data.nodes.private,
              data.nodes.readOnly,
            )
          : copy.kpiNodesEmpty,
      path: caps.canNodes ? ROUTE_BY_ID.nodes.path : null,
    });
  }
  const hasDateRange = Boolean(data.dateRange);
  const isTodayOnlyRange = Boolean(
    data.dateRange &&
    data.dateRange.days === 1 &&
    data.dateRange.startDate === data.dateRange.endDate &&
    data.dateRange.endDate === todayIsoDay(),
  );
  if (data.notifications) {
    list.push({
      metric: "notifications",
      badgeId: "notifications",
      tone:
        data.notifications.failed > 0
          ? "is-danger"
          : data.notifications.pending > 0
            ? "is-orange"
            : data.notifications.sentToday > 0 ||
                data.notifications.rulesEnabled > 0
              ? "is-green"
              : "is-neutral",
      alert:
        data.notifications.failed > 0
          ? {
              text: copy.kpiFailedPill(data.notifications.failed),
              tone: "is-danger",
            }
          : null,
      label:
        hasDateRange && !isTodayOnlyRange
          ? copy.kpiNotificationsRange
          : copy.kpiNotifications,
      valueTitle: data.notifications.sentToday.toLocaleString(),
      valueClass: "ap-kpi-value",
      valueNode: (
        <AnimatedNumber
          value={data.notifications.sentToday}
          format={formatCompactCount}
        />
      ),
      meta: data.notifications.degraded
        ? copy.kpiDegradedMeta
        : copy.kpiNotificationsSub(
            data.notifications.rulesEnabled,
            data.notifications.rulesTotal,
            data.notifications.pending,
          ),
      path: caps.canNotifications ? ROUTE_BY_ID.notifications.path : null,
    });
  }
  if (data.oplogs) {
    list.push({
      metric: "oplogs",
      badgeId: "oplogs",
      tone: data.oplogs.failed24h > 0 ? "is-danger" : "is-neutral",
      alert:
        data.oplogs.failed24h > 0
          ? {
              text: copy.kpiFailedPill(data.oplogs.failed24h),
              tone: "is-danger",
            }
          : null,
      label: hasDateRange
        ? isTodayOnlyRange
          ? copy.kpiOplogsToday
          : copy.kpiOplogsRange
        : copy.kpiOplogs,
      valueTitle: data.oplogs.total24h.toLocaleString(),
      valueClass: "ap-kpi-value",
      valueNode: (
        <AnimatedNumber
          value={data.oplogs.total24h}
          format={formatCompactCount}
        />
      ),
      meta: data.oplogs.degraded
        ? copy.kpiDegradedMeta
        : copy.kpiOplogsSub(
            Math.max(0, data.oplogs.total24h - data.oplogs.failed24h),
            data.oplogs.failed24h,
          ),
      path: caps.canOplogs ? ROUTE_BY_ID["security-oplogs"].path : null,
    });
  }
  if (list.length < 6) {
    list.push({
      metric: "workspace",
      badgeId: "workspace",
      tone: "is-neutral",
      alert: null,
      label: copy.kpiWorkspace,
      valueClass: "ap-kpi-value ap-kpi-value--dual",
      valueNode: (
        <>
          <AnimatedNumber value={data.projects.total} />
          <span className="ap-kpi-slash">/</span>
          <AnimatedNumber value={data.plugins.installed} />
        </>
      ),
      meta: copy.kpiWorkspaceSub(data.projects.active, data.plugins.enabled),
      path: caps.canProjects ? ROUTE_BY_ID.projects.path : null,
    });
  }
  return list;
}

export function buildDashboardModules(
  data: DashboardOverview,
  copy: DashboardCopy,
  caps: {
    canModels: boolean;
    canMcp: boolean;
    canSkills: boolean;
    canNodes: boolean;
    canProjects: boolean;
    canPlugins: boolean;
  },
): DashboardModuleTileSpec[] {
  return [
    {
      key: "models",
      icon: "aiCalls",
      tone: "blue",
      label: copy.modModels,
      ready: data.ai.modelsEnabled,
      total: data.ai.modelsTotal,
      ratioText: null,
      unit: copy.readyUnits.models,
      pct:
        data.ai.modelsTotal > 0
          ? Math.round((data.ai.modelsEnabled / data.ai.modelsTotal) * 100)
          : 0,
      color: "var(--dash-grad-blue, var(--viz-grad-1))",
      path: ROUTE_BY_ID["settings-models"].path,
      canOpen: caps.canModels,
    },
    {
      key: "sops",
      icon: "sops",
      tone: "cyan",
      label: copy.modSops,
      ready: data.sops.total,
      total: data.sops.total,
      ratioText: `${data.sops.total} ${copy.readyUnits.sops} · ${copy.sopsStepsUnit(data.sops.stepsTotal)}`,
      unit: copy.readyUnits.sops,
      pct: data.sops.total > 0 ? 100 : 0,
      color: "var(--dash-grad-sky, var(--viz-grad-1))",
      path: ROUTE_BY_ID["settings-sops"].path,
      canOpen: caps.canModels,
    },
    {
      key: "mcp",
      icon: "mcp",
      tone: "cyan",
      label: copy.modMcp,
      ready: data.tools.mcpServersConnected,
      total: data.tools.mcpServers,
      ratioText: null,
      unit: copy.readyUnits.mcp,
      pct:
        data.tools.mcpServers > 0
          ? Math.round(
              (data.tools.mcpServersConnected / data.tools.mcpServers) * 100,
            )
          : 0,
      color: "var(--dash-grad-azure, var(--viz-grad-1))",
      path: ROUTE_BY_ID["settings-mcp"].path,
      canOpen: caps.canMcp,
    },
    {
      key: "skills",
      icon: "skills",
      tone: "orange",
      label: copy.modSkills,
      ready: data.tools.skillsEnabled,
      total: data.tools.skills,
      ratioText: null,
      unit: copy.readyUnits.skills,
      pct:
        data.tools.skills > 0
          ? Math.round((data.tools.skillsEnabled / data.tools.skills) * 100)
          : 0,
      color: "var(--dash-grad-sky, var(--viz-grad-1))",
      path: ROUTE_BY_ID["settings-skills"].path,
      canOpen: caps.canSkills,
    },
    data.nodes
      ? {
          key: "nodes",
          icon: "nodes",
          tone:
            data.nodes.online > 0
              ? "green"
              : data.nodes.total > 0
                ? "orange"
                : "neutral",
          label: copy.modNodes,
          ready: data.nodes.online,
          total: data.nodes.total,
          ratioText: null,
          unit: copy.readyUnits.nodes,
          pct:
            data.nodes.total > 0
              ? Math.round((data.nodes.online / data.nodes.total) * 100)
              : 0,
          color:
            data.nodes.online > 0 ? "var(--dash-grad-green, var(--viz-grad-2))" : "var(--dash-grad-blue, var(--viz-grad-1))",
          path: ROUTE_BY_ID.nodes.path,
          canOpen: caps.canNodes,
        }
      : {
          key: "projects",
          icon: "workspace",
          tone: "blue",
          label: copy.modProjects,
          ready: data.projects.active,
          total: data.projects.total,
          ratioText: null,
          unit: copy.readyUnits.projects,
          pct:
            data.projects.total > 0
              ? Math.round((data.projects.active / data.projects.total) * 100)
              : 0,
          color: "var(--dash-grad-blue, var(--viz-grad-1))",
          path: ROUTE_BY_ID.projects.path,
          canOpen: caps.canProjects,
        },
    {
      key: "plugins",
      icon: "plugins",
      tone: "green",
      label: copy.modPlugins,
      ready: data.plugins.enabled,
      total: data.plugins.installed,
      ratioText: null,
      unit: copy.readyUnits.plugins,
      pct:
        data.plugins.installed > 0
          ? Math.round((data.plugins.enabled / data.plugins.installed) * 100)
          : 0,
      color: "var(--dash-grad-green, var(--viz-grad-2))",
      path: ROUTE_BY_ID["plugin-market"].path,
      canOpen: caps.canPlugins,
    },
  ];
}

export function DashboardKpiSection({
  cards,
  ariaLabel,
}: {
  cards: DashboardKpiCardSpec[];
  ariaLabel: string;
}) {
  return (
    <section
      className="ap-kpi-grid"
      data-kpi-count={cards.length}
      aria-label={ariaLabel}
    >
      {cards.map((card) => {
        const cardBody = (
          <>
            <div className="ap-kpi-top">
              <span className={`ap-app-badge ${card.tone}`}>
                <BadgeIcon id={card.badgeId} />
              </span>
              <div className="ap-kpi-top-right">
                {card.alert ? (
                  <span className={`ap-kpi-alert ${card.alert.tone}`}>
                    {card.alert.text}
                  </span>
                ) : null}
                {card.path ? (
                  <span className="ap-kpi-arrow" aria-hidden="true">
                    ↗
                  </span>
                ) : null}
              </div>
            </div>
            <div className="ap-kpi-label">{card.label}</div>
            <div className={card.valueClass} title={card.valueTitle}>
              {card.valueNode}
            </div>
            <div className="ap-kpi-meta">{card.meta}</div>
          </>
        );
        return card.path ? (
          <Card
            key={card.metric}
            className="ap-card ap-kpi-card"
            data-metric={card.metric}
            onClick={() => navigate(card.path!)}
          >
            {cardBody}
          </Card>
        ) : (
          <Card
            key={card.metric}
            className="ap-card ap-kpi-card is-static"
            data-metric={card.metric}
          >
            {cardBody}
          </Card>
        );
      })}
    </section>
  );
}

export function DashboardMidBento({
  data,
  copy,
  modules,
  canUsers,
  canOrgs,
  canRoles,
  hoveredToolSource,
  setHoveredToolSource,
}: {
  data: DashboardOverview;
  copy: DashboardCopy;
  modules: DashboardModuleTileSpec[];
  canUsers: boolean;
  canOrgs: boolean;
  canRoles: boolean;
  hoveredToolSource: string | null;
  setHoveredToolSource: (src: string | null) => void;
}) {
  const toolSegments: Array<{
    source: ToolSourceKind;
    count: number;
    color: string;
  }> = [
    {
      source: "external_mcp",
      count: data.tools.externalMcp,
      color: SOURCE_COLOR.external_mcp,
    },
    {
      source: "platform_mcp",
      count: data.tools.platformMcp,
      color: SOURCE_COLOR.platform_mcp,
    },
    {
      source: "builtin",
      count: data.tools.builtin,
      color: SOURCE_COLOR.builtin,
    },
    { source: "skill", count: data.tools.skills, color: SOURCE_COLOR.skill },
  ];
  const topTools = data.toolCalls.topTools.slice(0, 6);
  const maxToolCalls = topTools.reduce((m, item) => Math.max(m, item.count), 1);
  const policyText = data.toolCalls.defaultPolicy
    ? copy.policyLabels[data.toolCalls.defaultPolicy] ||
      data.toolCalls.defaultPolicy
    : "";

  return (
    <div className="ap-bento-mid">
      <div className="ap-card ap-panel">
        <header className="ap-panel-head">
          <div className="ap-panel-title-group">
            <h2 className="ap-panel-title">{copy.toolsPanelTitle}</h2>
            {data.tools.mcpAvgLatencyMs !== null ? (
              <span className="ap-panel-chip">
                {copy.mcpLatencyLabel(data.tools.mcpAvgLatencyMs)}
              </span>
            ) : null}
          </div>
          <Button
            htmlType="button"
            onClick={() => navigate(ROUTE_BY_ID["settings-approvals"].path)}
            variant="link"
            size="small"
            color="primary"
          >
            {copy.gotoApprovals}
            <AppIcon icon={ChevronRight} size={14} />
          </Button>
        </header>

        <div
          className="ap-donut-row"
          onMouseLeave={() => setHoveredToolSource(null)}
        >
          <DonutChart
            size={142}
            strokeWidth={10}
            segments={toolSegments.map((seg) => ({
              key: seg.source,
              label: copy.sourceLabels[seg.source],
              count: seg.count,
              color: seg.color,
            }))}
            centerValue={formatCompactCount(data.tools.total)}
            centerUnit={copy.toolsUnit}
            activeKey={hoveredToolSource}
            onHoverKey={setHoveredToolSource}
          />
          <div className="ap-donut-legend">
            {toolSegments.map((seg) => {
              const pct =
                data.tools.total > 0
                  ? Math.round((seg.count / data.tools.total) * 100)
                  : 0;
              const isFocused = hoveredToolSource === seg.source;
              return (
                <div
                  className={`ap-legend-row${isFocused ? " is-active" : ""}`}
                  key={seg.source}
                  onMouseEnter={() => setHoveredToolSource(seg.source)}
                >
                  <span className="ap-legend-name">
                    <span
                      className="ap-dot"
                      style={{ background: seg.color }}
                      aria-hidden="true"
                    />
                    <span>{copy.sourceLabels[seg.source]}</span>
                  </span>
                  <span className="ap-legend-val">
                    <b>{seg.count}</b>
                    <span className="ap-legend-pct">{pct}%</span>
                  </span>
                </div>
              );
            })}
            <div className="ap-rules-note">
              {policyText ? `${policyText} · ` : ""}
              {copy.approvalRulesMeta(data.toolCalls.approvalRulesCount)}
            </div>
          </div>
        </div>

        <div className="ap-sub-block">
          <div className="ap-sub-head">
            <span>{copy.topToolsTitle}</span>
            <b>{data.toolCalls.total.toLocaleString()}</b>
          </div>
          {topTools.length > 0 ? (
            <ul className="plain-list">
              {topTools.map((tool) => {
                const pct = Math.min(
                  100,
                  Math.max(6, Math.round((tool.count / maxToolCalls) * 100)),
                );
                return (
                  <li className="ap-rank-item" key={tool.key}>
                    <div className="ap-rank-top">
                      <div className="ap-rank-left">
                        <code className="ap-tool-code" title={tool.key}>
                          {tool.label}
                        </code>
                        <Tag color="default" className="ap-source-pill">
                          {copy.sourceLabels[tool.source]}
                        </Tag>
                      </div>
                      <b className="ap-rank-num">
                        {tool.count.toLocaleString()}
                      </b>
                    </div>
                    <div className="ap-bar-track" aria-hidden="true">
                      <span
                        className="ap-bar-fill"
                        style={{
                          width: `${pct}%`,
                          background: SOURCE_BAR_BG[tool.source],
                        }}
                      />
                    </div>
                  </li>
                );
              })}
            </ul>
          ) : (
            <EmptyData
              variant="plain"
              title={
                data.toolCalls.breakdownIncomplete
                  ? copy.topToolsIncompleteNote
                  : copy.noToolCalls
              }
              description=""
            />
          )}
          {data.toolCalls.breakdownIncomplete && topTools.length > 0 ? (
            <div className="ap-rules-note">{copy.topToolsIncompleteNote}</div>
          ) : null}
        </div>
      </div>

      <div className="ap-card ap-panel">
        <header className="ap-panel-head">
          <h2 className="ap-panel-title">{copy.modulesPanelTitle}</h2>
        </header>

        <div className="ap-module-grid">
          {modules.map((mod) => {
            const pct = Math.min(100, Math.max(0, mod.pct));
            const body = (
              <>
                <div className="ap-module-top">
                  <div className="left flex items-center">
                    <span
                      className={`ap-app-badge ap-app-badge--sm is-${mod.tone}`}
                    >
                      <BadgeIcon id={mod.icon} />
                    </span>
                    <div className="ap-module-name">{mod.label}</div>
                  </div>
                  {mod.canOpen ? (
                    <span className="ap-module-arrow" aria-hidden="true">
                      ›
                    </span>
                  ) : null}
                </div>

                <div className="ap-module-ratio">
                  {mod.ratioText ? (
                    mod.ratioText
                  ) : (
                    <>
                      <b>{mod.ready}</b> / {mod.total} {mod.unit}
                    </>
                  )}
                </div>
                <div className="ap-bar-track" aria-hidden="true">
                  <span
                    className="ap-bar-fill"
                    style={{ width: `${pct}%`, background: mod.color }}
                  />
                </div>
              </>
            );
            return mod.canOpen ? (
              <div
                key={mod.key}
                className="ap-module-tile"
                onClick={() => navigate(mod.path)}
              >
                {body}
              </div>
            ) : (
              <div key={mod.key} className="ap-module-tile is-static">
                {body}
              </div>
            );
          })}
        </div>

        {data.organization ? (
          <div className="ap-sub-block">
            <div className="ap-sub-head">
              <span>{copy.orgTitle}</span>
            </div>
            <div className="ap-org-grid">
              {canUsers ? (
                <div
                  className="ap-org-tile"
                  onClick={() => navigate(ROUTE_BY_ID["settings-users"].path)}
                >
                  <span className="ap-org-lbl">{copy.orgUsers}</span>
                  <div className="ap-org-val">
                    <b>{data.organization.usersTotal}</b>
                    <small>{copy.orgUsersSub(data.organization.usersActive)}</small>
                  </div>
                </div>
              ) : (
                <div className="ap-org-tile is-static">
                  <span className="ap-org-lbl">{copy.orgUsers}</span>
                  <div className="ap-org-val">
                    <b>{data.organization.usersTotal}</b>
                    <small>{copy.orgUsersSub(data.organization.usersActive)}</small>
                  </div>
                </div>
              )}
              {canOrgs ? (
                <div
                  className="ap-org-tile"
                  onClick={() => navigate(ROUTE_BY_ID["settings-orgs"].path)}
                >
                  <span className="ap-org-lbl">{copy.orgOrgs}</span>
                  <b>{data.organization.orgsTotal}</b>
                </div>
              ) : (
                <div className="ap-org-tile is-static">
                  <span className="ap-org-lbl">{copy.orgOrgs}</span>
                  <b>{data.organization.orgsTotal}</b>
                </div>
              )}
              {canRoles ? (
                <div
                  className="ap-org-tile"
                  onClick={() => navigate(ROUTE_BY_ID["settings-roles"].path)}
                >
                  <span className="ap-org-lbl">{copy.orgRoles}</span>
                  <b>{data.organization.rolesTotal}</b>
                </div>
              ) : (
                <div className="ap-org-tile is-static">
                  <span className="ap-org-lbl">{copy.orgRoles}</span>
                  <b>{data.organization.rolesTotal}</b>
                </div>
              )}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export function DashboardRecentBento({
  data,
  copy,
  canProjects,
  canChat,
  onOpenChats,
}: {
  data: DashboardOverview;
  copy: DashboardCopy;
  canProjects: boolean;
  canChat: boolean;
  onOpenChats: () => void;
}) {
  const { language } = useTheme();
  return (
    <div className="ap-bento-bottom">
      <div className="ap-card ap-panel">
        <header className="ap-panel-head">
          <h2 className="ap-panel-title">{copy.projectsPanelTitle}</h2>
          {canProjects ? (
            <Button
              htmlType="button"
              onClick={() => navigate(ROUTE_BY_ID.projects.path)}
              variant="link"
              size="small"
              color="primary"
            >
              {copy.viewAll}
              <AppIcon icon={ChevronRight} size={14} />
            </Button>
          ) : null}
        </header>
        {data.recentProjects.length > 0 ? (
          <div className="ap-list">
            {data.recentProjects.map((proj) => {
              const rowBody = (
                <>
                  <div className="ap-list-main">
                    <span className="ap-list-title" title={proj.name}>
                      {proj.name}
                    </span>
                    {proj.status === "archived" ? (
                      <Tag color="default" className="tag">{copy.archivedTag}</Tag>
                    ) : null}
                  </div>
                  <div className="ap-list-meta">
                    <span>{copy.memberCount(proj.membersCount)}</span>
                    <span title={formatFullTimestamp(proj.updatedAt)}>{formatShortTimestamp(proj.updatedAt)}</span>
                    {canProjects ? (
                      <span className="ap-list-chev" aria-hidden="true">
                        ›
                      </span>
                    ) : null}
                  </div>
                </>
              );
              const targetPath =
                proj.id && proj.status !== "archived"
                  ? projectPath(proj.id, "project-overview")
                  : ROUTE_BY_ID.projects.path;
              return canProjects ? (
                <div
                  key={proj.id}
                  className="ap-list-row"
                  onClick={() => navigate(targetPath)}
                >
                  {rowBody}
                </div>
              ) : (
                <div key={proj.id} className="ap-list-row is-static">
                  {rowBody}
                </div>
              );
            })}
          </div>
        ) : (
          <EmptyData variant="plain" title={copy.noProjects} description="" />
        )}
      </div>

      <div className="ap-card ap-panel">
        <header className="ap-panel-head">
          <h2 className="ap-panel-title">{copy.chatsPanelTitle}</h2>
          {canChat ? (
            <Button
              htmlType="button"
              onClick={onOpenChats}
              variant="link"
              size="small"
              color="primary"
            >
              {copy.viewAll}
              <AppIcon icon={ChevronRight} size={14} />
            </Button>
          ) : null}
        </header>
        {data.recentSessions.length > 0 ? (
          <div className="ap-list ap-chat-list">
            {groupChatSessions(data.recentSessions, language).map((group) => (
              <section className="ap-chat-group" key={group.key}>
                <div className="ap-chat-group-head">
                  <span className="ap-chat-group-label">{group.label}</span>
                  <span className="ap-chat-group-count">{group.items.length}</span>
                </div>
                {group.items.map((sess) => {
                  const displayTitle = sess.title || copy.untitledSession;
                  const timeInfo = formatChatSessionTime(sess, language);
                  const rowBody = (
                    <div className="ap-list-main ap-chat-main">
                      <AppIcon className="ap-chat-icon" icon={FileText} size={14} />
                      <div className="ap-chat-copy">
                        <span className="ap-list-title ap-chat-title" title={displayTitle}>
                          {displayTitle}
                        </span>
                        <div className="ap-chat-meta">
                          {sess.tokens > 0 ? (
                            <span>{formatCompactCount(sess.tokens)} tok</span>
                          ) : null}
                          <span title={timeInfo.title}>{timeInfo.label || "—"}</span>
                        </div>
                      </div>
                    </div>
                  );
                  return canChat ? (
                    <div
                      key={sess.id}
                      className="ap-list-row ap-chat-row"
                      onClick={() =>
                        navigate(
                          `${ROUTE_BY_ID["langgraph-chat"].path}?session=${encodeURIComponent(sess.id)}`,
                        )
                      }
                    >
                      {rowBody}
                    </div>
                  ) : (
                    <div key={sess.id} className="ap-list-row ap-chat-row is-static">
                      {rowBody}
                    </div>
                  );
                })}
              </section>
            ))}
          </div>
        ) : (
          <EmptyData variant="plain" title={copy.noSessions} description="" />
        )}
      </div>
    </div>
  );
}
