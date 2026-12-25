/**
 * MCP 服务器授权列表面板：展示 OAuth 2.1 已授权客户端，支持按我的/全部查看与单条撤销。
 * 账号设置弹窗右栏只有约 550px：一行一条授权的行卡列表（名称 + 状态、令牌前缀 + 授权范围、
 * 最近使用 / 有效期收进 meta 行，操作固定右侧），不再用固定最小宽的表格横向滚动（WHTEST-2621）。
 */
import { useId } from "react";
import { useTheme, type Language } from "../../../../host";
import type { PlatformMcpGrantsState } from "./McpServers.hooks";
import type {
  PlatformMcpGrant,
  PlatformMcpGrantScope,
} from "./McpServers.types";
import { Button, Segmented, Tag } from "antd";
import { EmptyData } from "../../../../components/empty";

export interface PlatformGrantsPanelProps {
  state: PlatformMcpGrantsState;
  scope: PlatformMcpGrantScope;
  busyGrantId: string | null;
  onChangeScope: (next: PlatformMcpGrantScope) => void;
  onRevoke: (grant: PlatformMcpGrant) => void;
  onDelete: (grant: PlatformMcpGrant) => void;
  onManageTools: (grant: PlatformMcpGrant) => void;
}

interface GrantsCopy {
  title: string;
  activeBadge: (count: number) => string;
  filterAria: string;
  mine: string;
  all: string;
  lastUsedLabel: string;
  expiresLabel: string;
  authorizedBy: string;
  scopeTools: string;
  scopeRead: string;
  scopeCustom: (count: number) => string;
  statusActive: string;
  statusExpired: string;
  statusRevoked: string;
  neverUsed: string;
  revoke: string;
  revoking: string;
  delete: string;
  deleting: string;
  manageTools: string;
  emptyTitle: string;
  emptyDesc: string;
  retry: string;
  loading: string;
}

const GRANTS_COPY: Record<Language, GrantsCopy> = {
  zh: {
    title: "已授权客户端",
    activeBadge: (count) => `${count} 个有效`,
    filterAria: "授权列表视图范围",
    mine: "我的授权",
    all: "全部授权",
    lastUsedLabel: "最近使用",
    expiresLabel: "有效期至",
    authorizedBy: "授权人",
    scopeTools: "全部工具",
    scopeRead: "仅只读",
    scopeCustom: (count) => `${count} 个工具`,
    statusActive: "有效",
    statusExpired: "已过期",
    statusRevoked: "已撤销",
    neverUsed: "未使用",
    revoke: "撤销",
    revoking: "撤销中…",
    delete: "删除",
    deleting: "删除中…",
    manageTools: "工具权限",
    emptyTitle: "暂无 OAuth 授权记录",
    emptyDesc:
      "在 Cursor、Claude Code 或 VS Code 中填入上方 MCP 端点 URL，按浏览器提示完成授权后即可在此查看与撤销。",
    retry: "重试",
    loading: "正在加载授权列表…",
  },
  en: {
    title: "Authorized Clients",
    activeBadge: (count) => `${count} active`,
    filterAria: "Authorization list scope",
    mine: "Mine",
    all: "All",
    lastUsedLabel: "Last used",
    expiresLabel: "Expires",
    authorizedBy: "Authorized by",
    scopeTools: "All Tools",
    scopeRead: "Read-only",
    scopeCustom: (count) => `${count} tools`,
    statusActive: "Active",
    statusExpired: "Expired",
    statusRevoked: "Revoked",
    neverUsed: "Never",
    revoke: "Revoke",
    revoking: "Revoking…",
    delete: "Delete",
    deleting: "Deleting…",
    manageTools: "Tool access",
    emptyTitle: "No OAuth authorizations yet",
    emptyDesc:
      "Configure the MCP endpoint URL above in Cursor, Claude Code, or VS Code and approve in the browser to manage grants here.",
    retry: "Retry",
    loading: "Loading authorizations…",
  },
};

/** 状态标签的语义档：active 有状态点，过期 / 撤销同用状态语义。 */
const STATUS_TAG: Record<
  PlatformMcpGrant["status"],
  { className: string; color: "success" | "warning" | "default" }
> = {
  active: { className: "status status--success", color: "success" },
  expired: { className: "status status--warning", color: "warning" },
  revoked: { className: "status status--default", color: "default" },
};

function ShieldKeyIcon() {
  return (
    <svg
      className="ic"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z" />
      <path d="m9 12 2 2 4-4" />
    </svg>
  );
}

function formatGrantTime(iso: string, language: Language): string {
  const clean = iso.trim();
  if (!clean) return "—";
  const dt = new Date(clean);
  if (Number.isNaN(dt.getTime())) return clean;
  try {
    return new Intl.DateTimeFormat(language === "en" ? "en-US" : "zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(dt);
  } catch {
    return clean.slice(0, 16).replace("T", " ");
  }
}

function GrantScopeTag({ grant }: { grant: PlatformMcpGrant }) {
  const { language } = useTheme();
  const copy = GRANTS_COPY[language] ?? GRANTS_COPY.zh;
  const hasCustomTools = grant.allowedTools.length > 0;
  const label = hasCustomTools
    ? copy.scopeCustom(grant.allowedTools.length)
    : grant.scope === "mcp:read"
      ? copy.scopeRead
      : copy.scopeTools;
  const plain = grant.scope === "mcp:read" && !hasCustomTools;
  return (
    <Tag
      color={plain ? "default" : "processing"}
      className={plain ? "status no-circle" : "status status--accent no-circle"}
    >
      {label}
    </Tag>
  );
}

/** 单条授权的行卡：左列信息（名称 + 状态、前缀 + 范围、meta），右侧操作。 */
function GrantRow({
  grant,
  showUser,
  busy,
  copy,
  language,
  onRevoke,
  onDelete,
  onManageTools,
}: {
  grant: PlatformMcpGrant;
  showUser: boolean;
  busy: boolean;
  copy: GrantsCopy;
  language: Language;
  onRevoke: (grant: PlatformMcpGrant) => void;
  onDelete: (grant: PlatformMcpGrant) => void;
  onManageTools: (grant: PlatformMcpGrant) => void;
}) {
  const statusTag = STATUS_TAG[grant.status];
  const statusLabel =
    grant.status === "active"
      ? copy.statusActive
      : grant.status === "expired"
        ? copy.statusExpired
        : copy.statusRevoked;
  return (
    <li className="mcp-grant-row">
      <div className="mcp-grant-info">
        <div className="mcp-grant-head">
          <span className="mcp-grant-name" title={grant.clientName}>
            {grant.clientName}
          </span>
          <Tag color={statusTag.color} className={statusTag.className}>
            {statusLabel}
          </Tag>
        </div>
        <div className="mcp-grant-sub">
          {grant.tokenPrefix ? (
            <code className="mcp-grant-prefix" title={grant.tokenPrefix}>
              {grant.tokenPrefix}…
            </code>
          ) : null}
          <Tag color="default" className="status no-circle">
            OAuth 2.1
          </Tag>
          <GrantScopeTag grant={grant} />
        </div>
        <div className="mcp-grant-meta">
          <span>
            {grant.lastUsedAt
              ? `${copy.lastUsedLabel} ${formatGrantTime(grant.lastUsedAt, language)}`
              : copy.neverUsed}
          </span>
          <span>
            {copy.expiresLabel} {formatGrantTime(grant.expiresAt, language)}
          </span>
          {showUser && (grant.userName || grant.userEmail) ? (
            <span title={grant.userEmail ? `${grant.userName} · ${grant.userEmail}` : grant.userName}>
              {copy.authorizedBy} {grant.userName || grant.userId}
              {grant.userEmail ? ` · ${grant.userEmail}` : ""}
            </span>
          ) : null}
        </div>
      </div>
      <div className="mcp-grant-ops">
        <Button
          htmlType="button"
          className="btn btn-sm btn-ghost"
          disabled={busy}
          onClick={() => onManageTools(grant)}
          type="text"
          size="small"
        >
          {copy.manageTools}
        </Button>
        {grant.status === "active" ? (
          <Button
            htmlType="button"
            className="btn btn-sm btn-ghost mcp-delete-btn"
            disabled={busy}
            onClick={() => onRevoke(grant)}
            type="text"
            size="small"
          >
            {busy ? copy.revoking : copy.revoke}
          </Button>
        ) : (
          <Button
            htmlType="button"
            className="btn btn-sm btn-ghost mcp-delete-btn"
            disabled={busy}
            onClick={() => onDelete(grant)}
            type="text"
            size="small"
          >
            {busy ? copy.deleting : copy.delete}
          </Button>
        )}
      </div>
    </li>
  );
}

export function PlatformMcpGrantsPanel({
  state,
  scope,
  busyGrantId,
  onChangeScope,
  onRevoke,
  onDelete,
  onManageTools,
}: PlatformGrantsPanelProps) {
  const { language } = useTheme();
  const copy = GRANTS_COPY[language] ?? GRANTS_COPY.zh;
  const titleId = useId();
  const { data, loading, error, reload } = state;
  const showUserCol = data?.scope === "all";
  const items = data?.items ?? [];

  return (
    <article className="panel mcp-grants-panel">
      <div className="panel-header">
        <span className="panel-title" id={titleId}>
          <ShieldKeyIcon />
          {copy.title}
        </span>
        <div className="panel-actions mcp-grants-actions">
          {data ? (
            <span className="panel-badge">
              {copy.activeBadge(data.activeCount)}
            </span>
          ) : null}
          {data?.canManageAll ? (
            <Segmented<PlatformMcpGrantScope>
              className="mcp-grants-scope"
              aria-label={copy.filterAria}
              value={scope}
              size="small"
              options={[
                { value: "mine", label: copy.mine },
                { value: "all", label: copy.all },
              ]}
              onChange={onChangeScope}
            />
          ) : null}
        </div>
      </div>

      <div className="panel-body panel-body--flush">
        {error ? (
          <div
            className="callout callout--danger mcp-grants-error"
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

        {loading && !data ? (
          <div className="empty empty--compact">
            <div className="empty-desc">{copy.loading}</div>
          </div>
        ) : items.length === 0 ? (
          <EmptyData variant="plain" title={copy.emptyTitle} description={copy.emptyDesc} />
        ) : (
          <ul className="mcp-grant-list" aria-labelledby={titleId}>
            {items.map((grant) => (
              <GrantRow
                key={grant.id}
                grant={grant}
                showUser={showUserCol}
                busy={busyGrantId === grant.id}
                copy={copy}
                language={language}
                onRevoke={onRevoke}
                onDelete={onDelete}
                onManageTools={onManageTools}
              />
            ))}
          </ul>
        )}
      </div>
    </article>
  );
}
