/** MCP 服务器面板：端点、访问令牌轮换、服务启停、逐个工具开关与客户端接入配置。 */
import { useEffect, useMemo, useState } from "react";
import { useTheme, type Language } from "../../../../host";
import type { PlatformMcpStateResult } from "./McpServers.hooks";
import type { PlatformMcpTool } from "./McpServers.types";
import { McpErrorState, McpTableSkeleton } from "./McpServers.states";
import {
  McpChevronIcon,
  McpCodeIcon,
  McpCopyIcon,
  McpLayersIcon,
  McpPlayIcon,
  McpRefreshIcon,
  McpServerIcon,
} from "./McpServers.icons";
import { Button, Input, Segmented, Switch, Tag } from "antd";
import { EmptyData } from "../../../../components/empty";
import { groupPlatformTools } from "./McpServers.toolGroups";

export interface PlatformPanelProps {
  state: PlatformMcpStateResult;
  view: "server" | "tools";
  /** ai.mcp.edit：服务启停与逐个 / 批量工具开关（全局配置）。 */
  canEdit: boolean;
  /** ai.mcp.test：「测试调用」。 */
  canTest: boolean;
  /** 轮换后的一次性明文令牌；关闭提示后清空。 */
  rawToken: string | null;
  busyTool: string | null;
  togglingPlatform: boolean;
  testing: boolean;
  regenerating: boolean;
  onCopy: (text: string, label: string) => void;
  onTest: () => void;
  onTogglePlatform: () => void;
  onRegenerate: () => void;
  onToggleTool: (tool: PlatformMcpTool) => void;
  onToggleGroup: (groupKey: string, tools: PlatformMcpTool[], exposed: boolean) => void;
  onDismissToken: () => void;
}

interface PlatformCopy {
  title: string;
  running: string;
  disabled: string;
  toggleServerAria: (enabled: boolean) => string;
  endpointLabel: string;
  endpointAria: string;
  copy: string;
  testing: string;
  testCall: string;
  tokenLabel: string;
  tokenEmpty: string;
  regenerating: string;
  regenerate: string;
  rawTokenNotice: string;
  rawTokenAria: string;
  saved: string;
  transport: string;
  auth: string;
  rateLimit: string;
  rateUnit: (n: number) => string;
  scope: string;
  toolsTitle: string;
  toolsEmpty: string;
  modeWrite: string;
  modeRead: string;
  toggleToolAria: (exposed: boolean, name: string) => string;
  disableGroup: string;
  enableGroup: string;
  expandGroup: (label: string) => string;
  collapseGroup: (label: string) => string;
  clientTitle: string;
  clientModeAria: string;
  clientModeOauth: string;
  clientModeToken: string;
  clientOauthHint: string;
  copyConfig: string;
  clientEmpty: string;
  copyEndpointName: string;
  copyTokenName: string;
  copyConfigName: string;
  retry: string;
}

const PLATFORM_COPY: Record<Language, PlatformCopy> = {
  zh: {
    title: "MCP 服务器",
    running: "运行中",
    disabled: "已停用",
    toggleServerAria: (enabled) =>
      enabled ? "停用 MCP 服务器" : "启用 MCP 服务器",
    endpointLabel: "端点",
    endpointAria: "MCP 服务器端点",
    copy: "复制",
    testing: "测试中…",
    testCall: "测试调用",
    tokenLabel: "访问令牌",
    tokenEmpty: "未生成",
    regenerating: "生成中…",
    regenerate: "重新生成",
    rawTokenNotice:
      "新令牌仅显示一次，关闭后只能再次轮换；下方客户端配置已临时填入该令牌",
    rawTokenAria: "新访问令牌",
    saved: "已保存",
    transport: "传输",
    auth: "认证",
    rateLimit: "限流",
    rateUnit: (n) => (n > 0 ? `${n} 次/分钟` : "不限流"),
    scope: "范围",
    toolsTitle: "对外暴露的工具",
    toolsEmpty: "平台侧尚未注册可暴露的工具。",
    modeWrite: "写",
    modeRead: "读",
    toggleToolAria: (exposed, name) => `${exposed ? "关闭" : "暴露"} ${name}`,
    disableGroup: "全部关闭",
    enableGroup: "全部开启",
    expandGroup: (label) => `展开 ${label}`,
    collapseGroup: (label) => `收起 ${label}`,
    clientTitle: "客户端接入",
    clientModeAria: "客户端接入认证方式",
    clientModeOauth: "OAuth 授权",
    clientModeToken: "访问令牌",
    clientOauthHint:
      "推荐：仅配置端点即可，支持 OAuth 2.1 的客户端会自动打开浏览器完成登录授权。",
    copyConfig: "复制配置",
    clientEmpty: "暂无接入配置",
    copyEndpointName: "端点",
    copyTokenName: "访问令牌",
    copyConfigName: "客户端配置",
    retry: "重试",
  },
  en: {
    title: "MCP Server",
    running: "Active",
    disabled: "Disabled",
    toggleServerAria: (enabled) =>
      enabled ? "Disable MCP Server" : "Enable MCP Server",
    endpointLabel: "Endpoint",
    endpointAria: "MCP Server Endpoint",
    copy: "Copy",
    testing: "Testing…",
    testCall: "Test",
    tokenLabel: "Access Token",
    tokenEmpty: "Not generated",
    regenerating: "Rotating…",
    regenerate: "Rotate",
    rawTokenNotice:
      "This token is shown once; the client config below temporarily includes it",
    rawTokenAria: "New access token",
    saved: "Saved",
    transport: "Transport",
    auth: "Auth",
    rateLimit: "Rate Limit",
    rateUnit: (n) => (n > 0 ? `${n} req/min` : "Unlimited"),
    scope: "Scope",
    toolsTitle: "Exposed Tools",
    toolsEmpty: "No exposable tools registered yet.",
    modeWrite: "Write",
    modeRead: "Read",
    toggleToolAria: (exposed, name) =>
      `${exposed ? "Disable" : "Expose"} ${name}`,
    disableGroup: "Disable all",
    enableGroup: "Enable all",
    expandGroup: (label) => `Expand ${label}`,
    collapseGroup: (label) => `Collapse ${label}`,
    clientTitle: "Client Config",
    clientModeAria: "Client authentication mode",
    clientModeOauth: "OAuth 2.1",
    clientModeToken: "Bearer Token",
    clientOauthHint:
      "Recommended: configure only the endpoint URL; OAuth 2.1 clients open your browser to authorize automatically.",
    copyConfig: "Copy Config",
    clientEmpty: "No client configuration available",
    copyEndpointName: "endpoint",
    copyTokenName: "access token",
    copyConfigName: "client config",
    retry: "Retry",
  },
};

function localizeScope(scope: string, language: Language): string {
  if (language === "en" && scope === "当前工作区") return "Current workspace";
  return scope;
}

export function PlatformMcpPanel({
  state,
  view,
  canEdit,
  canTest,
  rawToken,
  busyTool,
  togglingPlatform,
  testing,
  regenerating,
  onCopy,
  onTest,
  onTogglePlatform,
  onRegenerate,
  onToggleTool,
  onToggleGroup,
  onDismissToken,
}: PlatformPanelProps) {
  const { language } = useTheme();
  const copy = PLATFORM_COPY[language] ?? PLATFORM_COPY.zh;
  const { data, error, reload } = state;
  const [configMode, setConfigMode] = useState<"oauth" | "token">("oauth");
  // 按模块分组的工具列表默认全部收起，避免大量工具铺满面板。
  const [expandedGroups, setExpandedGroups] = useState<Set<string>>(() => new Set());
  const toolGroups = useMemo(
    () => groupPlatformTools(data?.tools ?? [], language),
    [data?.tools, language],
  );

  // 刚轮换静态令牌时自动切到「访问令牌」示例，方便立刻复制带明文令牌的配置。
  useEffect(() => {
    if (rawToken) setConfigMode("token");
  }, [rawToken]);

  if (!data) {
    return error ? (
      <McpErrorState message={error} onRetry={() => void reload()} />
    ) : (
      <McpTableSkeleton rows={3} />
    );
  }

  const resolvedTokenConfig =
    rawToken && data.maskedToken && data.clientConfig
      ? data.clientConfig.split(data.maskedToken).join(rawToken)
      : data.clientConfig;
  const activeClientConfig =
    configMode === "oauth" ? data.oauthClientConfig : resolvedTokenConfig;

  return (
    <div className="mcp-server-layout">
      {error ? (
        <div
          className="callout callout--danger inline-feedback mcp-feedback"
          role="alert"
        >
          <span>{error}</span>
          <Button
            htmlType="button"
            className="btn btn-sm btn-ghost"
            onClick={() => void reload()}
            type="text"
            size="small"
          >
            {copy.retry}
          </Button>
        </div>
      ) : null}

      {view === "server" ? (
        <div className="panel mcp-hero">
        <div className="panel-header">
          <span className="panel-title">
            <McpServerIcon />
            {copy.title}
          </span>
          <div className="panel-actions mcp-hero-actions">
            <Tag
              color={data.enabled ? "success" : "default"}
              className={
                data.enabled
                  ? "status status--success"
                  : "status status--default"
              }
            >
              {data.enabled ? copy.running : copy.disabled}
            </Tag>
            <Switch
              checked={data.enabled}
              aria-label={copy.toggleServerAria(data.enabled)}
              disabled={!canEdit || togglingPlatform}
              onChange={() => onTogglePlatform()}
            />
          </div>
        </div>
        <div className="panel-body">
          <div className="mcp-endpoint-line">
            <div className="field">
              <label className="field-label" htmlFor="mcp-platform-endpoint">
                {copy.endpointLabel}
              </label>
              <div className="input-group">
                <Input
                  className="input mcp-mono"
                  id="mcp-platform-endpoint"
                  type="text"
                  readOnly
                  value={data.endpoint}
                  aria-label={copy.endpointAria}
                />
                <Button
                  htmlType="button"
                  className="btn"
                  onClick={() => onCopy(data.endpoint, copy.copyEndpointName)}
                >
                  <McpCopyIcon />
                  {copy.copy}
                </Button>
              </div>
            </div>
            {canTest ? (
              <Button
                htmlType="button"
                className="btn"
                onClick={onTest}
                disabled={testing}
              >
                <McpPlayIcon />
                {testing ? copy.testing : copy.testCall}
              </Button>
            ) : null}
          </div>

          <div className="mcp-token-line">
            <span>{copy.tokenLabel}</span>
            <code>{data.maskedToken || copy.tokenEmpty}</code>
            {/* 令牌按用户隔离（WHTEST-1301）：轮换的是自己的个人令牌，登录即可，不按能力位显隐。 */}
            <Button
              className="btn btn-ghost"
              onClick={onRegenerate}
              disabled={regenerating}
              variant="text"
            >
              <McpRefreshIcon />
              {regenerating ? copy.regenerating : copy.regenerate}
            </Button>
          </div>

          {rawToken ? (
            <div
              className="callout callout--warning mcp-raw-token"
              role="status"
            >
              <div className="mcp-raw-token-head">{copy.rawTokenNotice}</div>
              <div className="input-group">
                <Input
                  className="input mcp-mono"
                  type="text"
                  readOnly
                  value={rawToken}
                  aria-label={copy.rawTokenAria}
                  onFocus={(event) => event.currentTarget.select()}
                />
                <Button
                  htmlType="button"
                  className="btn btn-sm"
                  onClick={() => onCopy(rawToken, copy.copyTokenName)}
                  size="small"
                >
                  {copy.copy}
                </Button>
                <Button
                  htmlType="button"
                  className="btn btn-sm btn-ghost"
                  onClick={onDismissToken}
                  type="text"
                  size="small"
                >
                  {copy.saved}
                </Button>
              </div>
            </div>
          ) : null}

          <div className="mcp-server-meta">
            <span>
              {copy.transport} <b>{data.transport}</b>
            </span>
            <span>
              {copy.auth} <b>{data.authType}</b>
            </span>
            <span>
              {copy.rateLimit} <b>{copy.rateUnit(data.rateLimitPerMin)}</b>
            </span>
            <span>
              {copy.scope} <b>{localizeScope(data.scope, language)}</b>
            </span>
          </div>
        </div>
      </div>
      ) : null}

      {view === "tools" ? (
        <article className="panel mcp-tab-panel mcp-tools-panel">
          <div className="panel-header">
            <span className="panel-title">
              <McpLayersIcon />
              {copy.toolsTitle}
            </span>
            <span className="panel-badge">
              {data.exposedCount} / {data.totalToolsCount}
            </span>
          </div>
          <div className="panel-body panel-body--flush">
            {toolGroups.length === 0 ? (
              <EmptyData
                variant="plain"
                title={copy.toolsEmpty}
                description=""
              />
            ) : (
              toolGroups.map((group) => {
                const open = expandedGroups.has(group.key);
                const anyExposed = group.tools.some((tool) => tool.exposed);
                const groupBusy = busyTool === `__group__:${group.key}`;
                return (
                  <section className="mcp-tool-group" key={group.key}>
                    <div className="mcp-tool-group-head-row">
                      <Button
                        htmlType="button"
                        variant="text"
                        color="default"
                        className="mcp-tool-group-head"
                        aria-expanded={open}
                        aria-label={
                          open ? copy.collapseGroup(group.label) : copy.expandGroup(group.label)
                        }
                        onClick={() =>
                          setExpandedGroups((prev) => {
                            const next = new Set(prev);
                            if (next.has(group.key)) next.delete(group.key);
                            else next.add(group.key);
                            return next;
                          })
                        }
                      >
                        <McpChevronIcon open={open} />
                        <span className="mcp-tool-group-label" title={group.label}>
                          {group.label}
                        </span>
                        <span className="mcp-tool-group-count">{group.tools.length}</span>
                      </Button>
                      <Switch
                        className="mcp-tool-group-switch"
                        checked={anyExposed}
                        loading={groupBusy}
                        disabled={!canEdit || Boolean(busyTool)}
                        title={`${anyExposed ? copy.disableGroup : copy.enableGroup} ${group.label}`}
                        aria-label={`${anyExposed ? copy.disableGroup : copy.enableGroup} ${group.label}`}
                        onChange={(checked) => onToggleGroup(group.key, group.tools, checked)}
                      />
                    </div>
                    {open ? (
                      <div className="mcp-tool-group-list">
                        {group.tools.map((tool) => (
                          <div className="mcp-tool-row" key={tool.name}>
                            <div className="mcp-tool-copy">
                              <div className="mcp-tool-name">
                                {tool.name}
                                <Tag color={tool.mode === "写" ? "warning" : "default"}>
                                  {tool.mode === "写" ? copy.modeWrite : copy.modeRead}
                                </Tag>
                              </div>
                              <div className="mcp-tool-desc" title={tool.description || tool.mcpName}>
                                {tool.description || tool.mcpName}
                              </div>
                            </div>
                            <Switch
                              checked={tool.exposed}
                              aria-label={copy.toggleToolAria(tool.exposed, tool.name)}
                              disabled={!canEdit || busyTool === tool.name || groupBusy}
                              onChange={() => onToggleTool(tool)}
                            />
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </section>
                );
              })
            )}
          </div>
        </article>
      ) : null}

      {view === "server" ? (
        <article className="panel mcp-tab-panel mcp-client-panel">
          <div className="panel-header">
            <span className="panel-title">
              <McpCodeIcon />
              {copy.clientTitle}
            </span>
            <div className="panel-actions mcp-client-actions">
              <Segmented<"oauth" | "token">
                className="mcp-client-mode"
                aria-label={copy.clientModeAria}
                value={configMode}
                size="small"
                options={[
                  { value: "oauth", label: copy.clientModeOauth },
                  { value: "token", label: copy.clientModeToken },
                ]}
                onChange={setConfigMode}
              />
              <Button
                onClick={() => onCopy(activeClientConfig, copy.copyConfigName)}
                disabled={!activeClientConfig}
                variant="text"
                color="default"
              >
                <McpCopyIcon />
                {copy.copyConfig}
              </Button>
            </div>
          </div>
          <div className="panel-body panel-body--flush">
            {configMode === "oauth" ? (
              <p className="mcp-config-hint">{copy.clientOauthHint}</p>
            ) : null}
            <pre className="mcp-config">
              {activeClientConfig || copy.clientEmpty}
            </pre>
          </div>
        </article>
      ) : null}
    </div>
  );
}
