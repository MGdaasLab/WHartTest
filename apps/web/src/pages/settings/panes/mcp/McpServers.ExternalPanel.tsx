/** 外部 MCP 服务视图：概览数字、筛选工具栏、服务表格与逐行启停 / 连通性测试 / OAuth 授权 / 可见范围开关。 */
import { useState, type HTMLAttributes } from "react";
import { useTheme } from "../../../../host";
import type { Language } from "../../../../host/ThemeProvider";
import type { ExternalMcpListState } from "./McpServers.hooks";
import {
  MCP_SCOPE_FORBIDDEN_COPY,
  describeMcpScopeError,
  mcpServersApi,
  type ExternalTransportFilter,
  type ExternalStatusFilter,
} from "./McpServers.api";
import {
  canDeleteExternalServer,
  canEditExternalServer,
  canSwitchExternalScope,
  canTestExternalServer,
  type McpActionCaps,
} from './McpServers.caps';
import {
  transportLabel,
  type ExternalMcpServer,
  type ItemScope,
  type McpTestRecord,
  type McpTransportOption,
} from "./McpServers.types";
import {
  McpEmptyState,
  McpErrorState,
  McpTableSkeleton,
} from "./McpServers.states";
import { McpPlusIcon } from "./McpServers.icons";
import { OAUTH_COPY } from "./McpServers.OAuthDialog";
import "./McpServers.OAuthDialog.css";
import { Card, Button, Input, Select, Switch, Tag, type TableProps } from "antd";
import { AppTable as Table, numberSorter, textSorter, timestampSorter } from "../../../../components/table";
import { RefreshCcw, Search } from "lucide-react";

/** 外部 MCP「公共 / 私有」相关文案（zh / en 对称）：胶囊开关（label 即 aria-label）、行内开关失败提示与弹窗单选。 */
export const MCP_SCOPE_COPY = {
  zh: {
    label: "可见范围",
    public: "公共",
    private: "私有",
    scopeLabel: "可见范围",
    scopePublic: "公共",
    scopePrivate: "私有",
    scopePublicOnlyAdmins: "仅管理员可创建公共项",
    dismiss: "关闭",
  },
  en: {
    label: "Visibility",
    public: "Public",
    private: "Private",
    scopeLabel: "Visibility",
    scopePublic: "Public",
    scopePrivate: "Private",
    scopePublicOnlyAdmins: "Only administrators can create public items",
    dismiss: "Dismiss",
  },
} satisfies Record<
  Language,
  {
    label: string;
    public: string;
    private: string;
    scopeLabel: string;
    scopePublic: string;
    scopePrivate: string;
    scopePublicOnlyAdmins: string;
    dismiss: string;
  }
>;

/** 外部 MCP 空态文案（zh / en 对称，WHTEST-974）：无匹配与未接入两态，含动作按钮。 */
export const MCP_EXTERNAL_EMPTY_COPY = {
  zh: {
    noMatchTitle: "没有匹配的服务",
    noMatchDesc: "调整搜索词或筛选条件后再试。",
    noMatchAction: "清除筛选",
    emptyTitle: "还没有接入外部 MCP 服务",
    emptyDesc: "接入后工具会出现在对话与任务的可调用清单中。",
    emptyAction: "添加服务",
  },
  en: {
    noMatchTitle: "No matching servers",
    noMatchDesc: "Adjust the search keyword or filters and try again.",
    noMatchAction: "Clear filters",
    emptyTitle: "No external MCP servers connected yet",
    emptyDesc:
      "Once connected, their tools appear in the callable list for chats and tasks.",
    emptyAction: "Add server",
  },
} satisfies Record<
  Language,
  {
    noMatchTitle: string;
    noMatchDesc: string;
    noMatchAction: string;
    emptyTitle: string;
    emptyDesc: string;
    emptyAction: string;
  }
>;

/** 外部 MCP 行操作文案（zh / en 对称）：全部动作行内平铺展示。 */
const MCP_EXTERNAL_ACTION_COPY = {
  zh: {
    title: "操作",
    test: "测试",
    testing: "测试中…",
    edit: "编辑",
    delete: "删除",
  },
  en: {
    title: "Actions",
    test: "Test",
    testing: "Testing…",
    edit: "Edit",
    delete: "Delete",
  },
} satisfies Record<
  Language,
  {
    title: string;
    test: string;
    testing: string;
    edit: string;
    delete: string;
  }
>;

/** 外部 MCP 服务面板的统计、筛选与表格文案（zh / en 对称）。 */
const MCP_EXTERNAL_PANEL_COPY = {
  zh: {
    colServer: "服务",
    colTransport: "传输",
    colTools: "工具",
    colStatus: "状态",
    colLastTest: "最近测试",
    colEnabled: "启用",
    inspectTools: "查看已发现的工具",
    statusDisabled: "已停用",
    statusConnected: "已连接",
    statusFailed: "连接失败",
    statusUntested: "未测试",
    testPassed: "通",
    testFailed: "失败",
    statConnected: "已连接服务",
    statTools: "可用工具",
    statCalls: "今日调用",
    statLatency: "平均响应",
    searchPlaceholder: "搜索服务或地址",
    searchAria: "搜索外部 MCP 服务",
    filterTransportAria: "按传输筛选",
    allTransports: "全部传输",
    filterStatusAria: "按状态筛选",
    allStatuses: "全部状态",
    clear: "清除",
    refresh: "刷新",
    refreshing: "刷新中…",
    retry: "重试",
    makePublic: "设为公共",
    makePrivate: "设为私有",
    enable: "启用",
    disable: "停用",
  },
  en: {
    colServer: "Server",
    colTransport: "Transport",
    colTools: "Tools",
    colStatus: "Status",
    colLastTest: "Last test",
    colEnabled: "Enabled",
    inspectTools: "Inspect discovered tools",
    statusDisabled: "Disabled",
    statusConnected: "Connected",
    statusFailed: "Connection failed",
    statusUntested: "Untested",
    testPassed: "OK",
    testFailed: "Failed",
    statConnected: "Connected servers",
    statTools: "Available tools",
    statCalls: "Calls today",
    statLatency: "Avg latency",
    searchPlaceholder: "Search servers or URLs",
    searchAria: "Search external MCP servers",
    filterTransportAria: "Filter by transport",
    allTransports: "All transports",
    filterStatusAria: "Filter by status",
    allStatuses: "All statuses",
    clear: "Clear",
    refresh: "Refresh",
    refreshing: "Refreshing…",
    retry: "Retry",
    makePublic: "Make public",
    makePrivate: "Make private",
    enable: "Enable",
    disable: "Disable",
  },
} satisfies Record<
  Language,
  {
    colServer: string;
    colTransport: string;
    colTools: string;
    colStatus: string;
    colLastTest: string;
    colEnabled: string;
    inspectTools: string;
    statusDisabled: string;
    statusConnected: string;
    statusFailed: string;
    statusUntested: string;
    testPassed: string;
    testFailed: string;
    statConnected: string;
    statTools: string;
    statCalls: string;
    statLatency: string;
    searchPlaceholder: string;
    searchAria: string;
    filterTransportAria: string;
    allTransports: string;
    filterStatusAria: string;
    allStatuses: string;
    clear: string;
    refresh: string;
    refreshing: string;
    retry: string;
    makePublic: string;
    makePrivate: string;
    enable: string;
    disable: string;
  }
>;
type McpExternalPanelCopy = (typeof MCP_EXTERNAL_PANEL_COPY)["zh"];

export interface ExternalMcpFilters {
  keyword: string;
  transport: ExternalTransportFilter;
  status: ExternalStatusFilter;
}

export interface ExternalPanelProps {
  state: ExternalMcpListState;
  filters: ExternalMcpFilters;
  hasFilters: boolean;
  busy: { id: string; kind: "test" | "toggle" | "delete" } | null;
  testResults: Record<string, McpTestRecord>;
  /** 操作级能力位（composition.uiCapabilities）：公共项按动作点显隐，私有项自助；页面不判权。 */
  caps: McpActionCaps;
  onAdd: () => void;
  onEdit: (server: ExternalMcpServer) => void;
  onDelete: (server: ExternalMcpServer) => void;
  onInspectTools: (server: ExternalMcpServer) => void;
  onFilterChange: (patch: Partial<ExternalMcpFilters>) => void;
  onResetFilters: () => void;
  onTest: (server: ExternalMcpServer) => void;
  onToggle: (server: ExternalMcpServer) => void;
  /** 打开 OAuth 授权对话框（未授权时正常入口，已授权时查看 / 断开）。 */
  onAuthorize: (server: ExternalMcpServer) => void;
}

function statusColor(server: ExternalMcpServer): string {
  if (!server.enabled || server.status === "未测试") return "default";
  return server.status === "已连接" ? "success" : "error";
}

function statusClass(server: ExternalMcpServer): string {
  if (!server.enabled || server.status === "未测试") return "status status--default";
  return server.status === "已连接" ? "status status--success" : "status status--danger";
}

function statusText(server: ExternalMcpServer, copy: McpExternalPanelCopy): string {
  if (!server.enabled) return copy.statusDisabled;
  if (server.status === "已连接") return copy.statusConnected;
  if (server.status === "连接失败") return copy.statusFailed;
  return server.status === "未测试" || !server.status ? copy.statusUntested : server.status;
}

/** 传输下拉的选项与后端 add_external_mcp 接受的原值一一对应。 */
const TRANSPORT_OPTIONS: Array<{ value: McpTransportOption; label: string }> = [
  { value: "streamable-http", label: "streamable-http" },
  { value: "sse", label: "sse" },
];

export function ExternalMcpPanel({
  state,
  filters,
  hasFilters,
  busy,
  testResults,
  caps,
  onAdd,
  onEdit,
  onDelete,
  onInspectTools,
  onFilterChange,
  onResetFilters,
  onTest,
  onToggle,
  onAuthorize,
}: ExternalPanelProps) {
  const { language } = useTheme();
  const oauthCopy = OAUTH_COPY[language];
  const scopeCopy = MCP_SCOPE_COPY[language];
  const emptyCopy = MCP_EXTERNAL_EMPTY_COPY[language];
  const actionCopy = MCP_EXTERNAL_ACTION_COPY[language];
  const panelCopy = MCP_EXTERNAL_PANEL_COPY[language];
  const { data, loading, refreshing, error, reload } = state;
  /** 正在切换可见范围的那一行与最近一次失败提示（面板自持：提交期间该行胶囊禁用）。 */
  const [scopeBusyId, setScopeBusyId] = useState<string | null>(null);
  const [scopeError, setScopeError] = useState<string | null>(null);
  const items = data?.items ?? [];
  const summary = data?.summary;

  /** 行内可见范围开关：复用编辑接口只改 scope；成功后按列表既有口径重拉，失败在面板内提示。 */
  const changeScope = async (server: ExternalMcpServer, next: ItemScope) => {
    if (next === server.scope || scopeBusyId !== null) return;
    setScopeBusyId(server.id);
    setScopeError(null);
    try {
      await mcpServersApi.updateExternal(server.id, { scope: next });
      await reload();
    } catch (err) {
      setScopeError(describeMcpScopeError(err, language));
    } finally {
      setScopeBusyId(null);
    }
  };

  const columns: TableProps<ExternalMcpServer>["columns"] = [
    {
      title: panelCopy.colServer,
      key: "name",
      sorter: textSorter<ExternalMcpServer>((server) => server.name),
      render: (_, server) => (
        <div className="cell-text">
          <strong>{server.name}</strong>
          <span className="mcp-command" title={server.command}>
            {server.command || "—"}
          </span>
        </div>
      ),
    },
    {
      title: panelCopy.colTransport,
      key: "transport",
      sorter: textSorter<ExternalMcpServer>((server) => transportLabel(server.transport)),
      width: 156,
      render: (_, server) => (
        <Tag color="default" className="status no-circle mcp-mono">{transportLabel(server.transport)}</Tag>
      ),
    },
    {
      title: panelCopy.colTools,
      key: "toolsCount",
      sorter: numberSorter<ExternalMcpServer>((server) => server.toolsCount),
      width: 104,
      render: (_, server) =>
        server.toolsCount > 0 ? (
          <Button
            htmlType="button"
            title={panelCopy.inspectTools}
            onClick={() => onInspectTools(server)}
            variant="text"
            color="primary"
          >
            {server.toolsCount}
          </Button>
        ) : (
          0
        ),
    },
    {
      title: panelCopy.colStatus,
      key: "status",
      sorter: textSorter<ExternalMcpServer>((server) => statusText(server, panelCopy)),
      width: 132,
      render: (_, server) => (
        <Tag
          color={statusColor(server)}
          className={statusClass(server)}
          title={server.lastError || undefined}
        >
          {statusText(server, panelCopy)}
        </Tag>
      ),
    },
    {
      title: panelCopy.colLastTest,
      key: "lastTest",
      sorter: timestampSorter<ExternalMcpServer>((server) => server.lastCheckedAt),
      width: 140,
      render: (_, server) => {
        const record = testResults[server.id];
        const label = record
          ? `${record.ok ? panelCopy.testPassed : panelCopy.testFailed}${record.latencyMs !== null ? ` · ${record.latencyMs}ms` : ""} · ${record.at}`
          : server.lastLatencyMs !== null
            ? `${server.status === "连接失败" ? panelCopy.testFailed : panelCopy.testPassed} · ${server.lastLatencyMs}ms`
            : "—";
        return (
          <span title={server.lastError || server.lastCheckedAt || undefined}>
            {label}
          </span>
        );
      },
    },
    {
      title: scopeCopy.scopePrivate,
      key: "scope",
      width: 88,
      className: "mcp-col-scope",
      align: "left" as const,
      sorter: textSorter<ExternalMcpServer>((server) => server.scope),
      render: (_, server) => {
        const canSwitchScope = canSwitchExternalScope(server, caps);
        const rowDisabled =
          (busy?.id === server.id && busy.kind === "test") ||
          (busy?.id === server.id && busy.kind === "toggle") ||
          (busy?.id === server.id && busy.kind === "delete");
        return (
          <Switch
            checked={server.scope === "private"}
            aria-label={
              server.scope === "private"
                ? `${panelCopy.makePublic} ${server.name}`
                : `${panelCopy.makePrivate} ${server.name}`
            }
            disabled={!canSwitchScope || rowDisabled || scopeBusyId === server.id}
            title={canSwitchScope ? undefined : MCP_SCOPE_FORBIDDEN_COPY[language]}
            onChange={(checked) =>
              void changeScope(server, checked ? "private" : "public")
            }
          />
        );
      },
    },
    {
      title: panelCopy.colEnabled,
      key: "enabled",
      sorter: numberSorter<ExternalMcpServer>((server) => server.enabled),
      width: 88,
      className: "mcp-col-state",
      align: "left" as const,
      render: (_, server) => {
        const canEdit = canEditExternalServer(server, caps);
        const rowDisabled =
          (busy?.id === server.id && busy.kind === "test") ||
          (busy?.id === server.id && busy.kind === "toggle") ||
          (busy?.id === server.id && busy.kind === "delete");
        return (
          <Switch
            checked={server.enabled}
            aria-label={`${server.enabled ? panelCopy.disable : panelCopy.enable} ${server.name}`}
            disabled={!canEdit || rowDisabled}
            onChange={() => onToggle(server)}
          />
        );
      },
    },
    {
      title: actionCopy.title,
      key: "actions",
      align: "center" as const,
      width: 300,
      className: "actions",
      render: (_, server) => {
        const isTesting = busy?.id === server.id && busy.kind === "test";
        const isToggling = busy?.id === server.id && busy.kind === "toggle";
        const isDeleting = busy?.id === server.id && busy.kind === "delete";
        const rowDisabled = isTesting || isToggling || isDeleting;
        // 逐行能力位（McpServers.caps.ts）：编辑、删除、测试 / OAuth 各自显隐，互不蕴含。
        const canEdit = canEditExternalServer(server, caps);
        const canDelete = canDeleteExternalServer(server, caps);
        const canTest = canTestExternalServer(server, caps);
        return (
          <div className="inline-row-actions mcp-row-actions">
            {canTest ? (
              <Button
                key="authorize"
                htmlType="button"
                disabled={rowDisabled}
                onClick={() => onAuthorize(server)}
                variant="text"
                color="default"
              >
                {server.oauth.authorized ? oauthCopy.authorizedShort : oauthCopy.authorize}
              </Button>
            ) : null}
            {canTest ? (
              <Button
                key="test"
                htmlType="button"
                disabled={rowDisabled}
                onClick={() => onTest(server)}
                variant="text"
                color="default"
              >
                {isTesting ? actionCopy.testing : actionCopy.test}
              </Button>
            ) : null}
            {canEdit ? (
              <Button
                key="edit"
                htmlType="button"
                disabled={rowDisabled}
                onClick={() => onEdit(server)}
                variant="text"
                color="default"
              >
                {actionCopy.edit}
              </Button>
            ) : null}
            {canDelete ? (
              <Button
                key="delete"
                htmlType="button"
                danger
                disabled={rowDisabled}
                onClick={() => onDelete(server)}
                variant="text"
                color="danger"
              >
                {actionCopy.delete}
              </Button>
            ) : null}
          </div>
        );
      },
    },
  ];

  if (loading && !data) return <McpTableSkeleton />;

  if (error && !data)
    return <McpErrorState message={error} onRetry={() => void reload()} />;

  return (
    <>
      {error ? (
        <div className="callout callout--danger inline-feedback mcp-feedback" role="alert">
          <span>{error}</span>
          <Button
            htmlType="button"
            className="btn btn-sm btn-ghost"
            onClick={() => void reload()}
            type="text"
            size="small"
          >
            {panelCopy.retry}
          </Button>
        </div>
      ) : null}
      {scopeError ? (
        <div className="callout callout--danger inline-feedback mcp-feedback" role="alert">
          <span>{scopeError}</span>
          <Button
            htmlType="button"
            className="btn btn-sm btn-ghost"
            onClick={() => setScopeError(null)}
            type="text"
            size="small"
          >
            {scopeCopy.dismiss}
          </Button>
        </div>
      ) : null}

      <div className="stat-grid mcp-stats">
        <Card className="stat-card">
          <div className="stat-label">{panelCopy.statConnected}</div>
          <div className="stat-value">
            {summary?.connectedCount ?? 0}
            <span className="stat-unit">/ {summary?.totalCount ?? 0}</span>
          </div>
        </Card>
        <Card className="stat-card">
          <div className="stat-label">{panelCopy.statTools}</div>
          <div className="stat-value">{summary?.availableTools ?? 0}</div>
        </Card>
        <Card className="stat-card">
          <div className="stat-label">{panelCopy.statCalls}</div>
          <div className="stat-value">{summary?.todayCalls ?? 0}</div>
        </Card>
        <Card className="stat-card">
          <div className="stat-label">{panelCopy.statLatency}</div>
          <div className="stat-value">
            {typeof summary?.avgLatencyMs === "number"
              ? Math.round(summary.avgLatencyMs)
              : "—"}
            <span className="stat-unit">
              {typeof summary?.avgLatencyMs === "number" ? "ms" : ""}
            </span>
          </div>
        </Card>
      </div>

      <div className="panel  page-panel mcp-panel">
        <div className="search-toolbar">
          <div className="search-box">
            <Input
              className="input"
              prefix={<Search size={15} style={{ color: "var(--text-ph)" }} />}
              value={filters.keyword}
              placeholder={panelCopy.searchPlaceholder}
              aria-label={panelCopy.searchAria}
              onChange={(event) =>
                onFilterChange({ keyword: event.target.value })
              }
            />
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={panelCopy.filterTransportAria}
                value={filters.transport}
                onChange={(value) =>
                  onFilterChange({
                    transport: value as ExternalTransportFilter,
                  })
                }
              >
                <Select.Option value="">{panelCopy.allTransports}</Select.Option>
                {TRANSPORT_OPTIONS.map((option) => (
                  <Select.Option key={option.value} value={option.value}>
                    {option.label}
                  </Select.Option>
                ))}
              </Select>
            </div>
            <div className="select-wrap select-wrap--auto">
              <Select
                className="select"
                aria-label={panelCopy.filterStatusAria}
                value={filters.status}
                onChange={(value) =>
                  onFilterChange({ status: value as ExternalStatusFilter })
                }
              >
                <Select.Option value="">{panelCopy.allStatuses}</Select.Option>
                <Select.Option value="已连接">{panelCopy.statusConnected}</Select.Option>
                <Select.Option value="连接失败">{panelCopy.statusFailed}</Select.Option>
              </Select>
            </div>
          </div>
          <div className="actions">
            {hasFilters ? (
              <Button
                htmlType="button"
                onClick={onResetFilters}
                type="primary"
              >
                {panelCopy.clear}
              </Button>
            ) : null}
            <Button
              onClick={() => void reload()}
              disabled={refreshing}

            >
              <RefreshCcw size={15} />
              {refreshing ? panelCopy.refreshing : panelCopy.refresh}
            </Button>
          </div>
        </div>

        {items.length === 0 ? (
          hasFilters ? (
            <McpEmptyState
              bare
              title={emptyCopy.noMatchTitle}
              desc={emptyCopy.noMatchDesc}
              action={
                <Button
                  htmlType="button"
                  className="btn btn-sm"
                  onClick={onResetFilters}
                  size="small"
                >
                  {emptyCopy.noMatchAction}
                </Button>
              }
            />
          ) : (
            <McpEmptyState
              bare
              title={emptyCopy.emptyTitle}
              desc={emptyCopy.emptyDesc}
              action={
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-primary"
                  onClick={onAdd}
                  type="primary"
                  size="small"
                >
                  <McpPlusIcon />
                  {emptyCopy.emptyAction}
                </Button>
              }
            />
          )
        ) : (
          <div className="table-wrap">
            <Table<ExternalMcpServer>
              className="table table--auto mcp-table"
              rowKey="id"
              columns={columns}
              dataSource={items}
              pagination={false}
              tableLayout="fixed"
              scroll={{ x: 1000, y: 360 }}
              onRow={(server) =>
                ({ "data-mcp-id": server.id }) as HTMLAttributes<HTMLElement>
              }
            />
          </div>
        )}
      </div>
    </>
  );
}
