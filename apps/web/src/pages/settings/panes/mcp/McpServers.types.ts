/**
 * MCP 服务（settings-mcp）的数据类型与响应归一化。
 *
 * 字段对齐 apps/server/src/wharttest_server/app.py 的 /api/v1/ai/mcp/* 路由：
 * - 外部服务 transport 后端支持 SSE / HTTP；
 * - 平台 MCP 的 GET 响应不回显明文 token（仅 maskedToken / hasToken），仅轮换接口返回一次性 rawToken。
 */

/** 界面上的传输选项；apiValue 是后端 add_external_mcp 接受的原值（暂不支持 stdio）。 */
export type McpTransportOption = 'streamable-http' | 'sse';

/** 外部 MCP 的可见范围：公共对全员可见；严格私有——只有创建者本人可见（管理员也看不到）。 */
export type ItemScope = 'public' | 'private';
export type ItemScopeFilter = 'all' | ItemScope;

export function asItemScope(value: unknown): ItemScope {
  return value === 'private' ? 'private' : 'public';
}

export const MCP_TRANSPORT_OPTIONS: Array<{ value: McpTransportOption; apiValue: string }> = [
  { value: 'streamable-http', apiValue: 'HTTP' },
  { value: 'sse', apiValue: 'SSE' },
];

export function apiTransportValue(option: McpTransportOption): string {
  return MCP_TRANSPORT_OPTIONS.find((item) => item.value === option)?.apiValue ?? 'HTTP';
}

/** 列表里的传输展示：后端存 HTTP，界面按 MCP 规范写 streamable-http。 */
export function transportLabel(raw: string): string {
  const value = raw.trim();
  if (!value) return '—';
  if (value.toLowerCase() === 'http') return 'streamable-http';
  if (value.toLowerCase() === 'sse') return 'sse';
  return value.toLowerCase();
}

export interface ExternalMcpTool {
  name: string;
  description: string;
  inputSchema?: Record<string, unknown>;
}

/** OAuth 授权流程形态：callback=平台自动回调换 token；manual=降级为手动粘贴。 */
export type ExternalMcpOauthMode = 'callback' | 'manual';

/** 外部 MCP 的 OAuth 授权状态（契约 docs/MCP-OAUTH.md §3，后端永远返回该对象）。 */
export interface ExternalMcpOauth {
  authorized: boolean;
  mode: ExternalMcpOauthMode | null;
  expiresAt: string | null;
  hasRefreshToken: boolean;
  authorizationServer: string | null;
  /** 最近一次失败原因：callback_unreachable / dynamic_registration_failed / token_exchange_failed 或可读文案。 */
  lastError: string | null;
}

/** POST …/oauth/start 的响应（契约 §4.1）。 */
export interface McpOauthStartResult {
  mode: ExternalMcpOauthMode;
  authorizeUrl: string;
  redirectUri: string | null;
  state: string | null;
  expiresAt: string | null;
  authorizationServer: string | null;
  resource: string | null;
  /** 降级原因：callback_unreachable / dynamic_registration_failed。 */
  reason: string | null;
}

/** exchange / token / disconnect 的统一响应（契约 §4.3、§4.4、§4.6）。 */
export interface McpOauthSaveResult {
  ok: boolean;
  oauth: ExternalMcpOauth;
}

export interface ExternalMcpServer {
  id: string;
  name: string;
  category: string;
  /** 远程 MCP 服务地址。 */
  command: string;
  transport: string;
  toolsCount: number;
  tools: ExternalMcpTool[];
  todayCalls: number;
  status: string;
  enabled: boolean;
  hasAuthToken: boolean;
  authTokenMasked: string;
  lastLatencyMs: number | null;
  lastError: string | null;
  lastCheckedAt: string | null;
  /** OAuth 授权状态；未配置过授权时 authorized=false。 */
  oauth: ExternalMcpOauth;
  scope: ItemScope;
  /** 私有项的创建者；公共项为 null。 */
  ownerUserId: string | null;
}

/** 直传访问令牌的请求体（契约 §4.4，accessToken 永不回显）。 */
export interface McpOauthTokenPayload {
  accessToken: string;
  refreshToken?: string;
  expiresIn?: number;
}

export interface ExternalMcpSummary {
  connectedCount: number;
  totalCount: number;
  availableTools: number;
  todayCalls: number;
  avgLatencyMs: number | null;
}

export interface ExternalMcpList {
  items: ExternalMcpServer[];
  total: number;
  summary: ExternalMcpSummary;
}

export interface ExternalMcpDraft {
  name: string;
  /** 后端原值（SSE / HTTP）。 */
  transport: string;
  command: string;
  authToken?: string;
  /** 不传由服务端决定：有管理权限默认 public、否则 private。 */
  scope?: ItemScope;
}

export interface ExternalMcpTestResult {
  ok: boolean;
  serverId: string;
  transport: string;
  toolsCount: number;
  tools: ExternalMcpTool[];
  latencyMs: number | null;
  status: string;
  /** 后端给出的可读测试结论（失败原因 / 发现工具数）。 */
  message?: string;
}

/** 最近一次连通性测试结果（后端不持久化，仅本页会话内展示）。 */
export interface McpTestRecord {
  ok: boolean;
  latencyMs: number | null;
  status: string;
  /** 本地时间 HH:mm:ss。 */
  at: string;
}

export interface PlatformMcpTool {
  name: string;
  mcpName: string;
  mode: string;
  description: string;
  exposed: boolean;
  domain: string;
}

export interface PlatformMcpState {
  enabled: boolean;
  endpoint: string;
  transport: string;
  authType: string;
  rateLimitPerMin: number;
  scope: string;
  hasToken?: boolean;
  maskedToken: string;
  emptyHint?: string;
  tools: PlatformMcpTool[];
  exposedCount: number;
  totalToolsCount: number;
  /** 客户端接入配置的 JSON 文本（Authorization 默认由后端写成掩码）。 */
  clientConfig: string;
  /** OAuth 2.1 免令牌客户端接入配置（仅填端点，客户端自动发现并走浏览器授权）。 */
  oauthClientConfig: string;
}

export type PlatformMcpGrantScope = 'mine' | 'all';
export type PlatformMcpGrantStatus = 'active' | 'expired' | 'revoked';

export interface PlatformMcpGrant {
  id: string;
  clientId: string;
  clientName: string;
  authType: string;
  scope: string;
  allowedTools: string[];
  userId: string;
  userName: string;
  userEmail: string;
  tokenPrefix: string;
  status: PlatformMcpGrantStatus;
  createdAt: string;
  lastUsedAt: string;
  expiresAt: string;
  revokedAt: string;
  revokedBy: string;
}

export interface PlatformMcpGrantList {
  items: PlatformMcpGrant[];
  canManageAll: boolean;
  activeCount: number;
  scope: PlatformMcpGrantScope;
}

export interface PlatformMcpTestResult {
  ok: boolean;
  endpoint: string;
  transport: string;
  exposedTools: string[];
  /** 平台 MCP 握手自检耗时（停用时可能为 null）。 */
  latencyMs: number | null;
}

export interface PlatformMcpTokenResult {
  rawToken: string;
  maskedToken: string;
  regeneratedAt: string;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asString(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function asNumber(value: unknown, fallback = 0): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function asBool(value: unknown, fallback = false): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function asNullableString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

function asOauthMode(value: unknown): ExternalMcpOauthMode | null {
  return value === 'callback' || value === 'manual' ? value : null;
}

export function normalizeExternalOauth(raw: unknown): ExternalMcpOauth {
  const item = asRecord(raw);
  return {
    authorized: asBool(item.authorized),
    mode: asOauthMode(item.mode),
    expiresAt: asNullableString(item.expiresAt),
    hasRefreshToken: asBool(item.hasRefreshToken),
    authorizationServer: asNullableString(item.authorizationServer),
    lastError: asNullableString(item.lastError),
  };
}

/** GET …/oauth/status 响应外层是 { oauth }，没有该字段时按未授权处理。 */
export function normalizeOauthStatus(raw: unknown): ExternalMcpOauth {
  return normalizeExternalOauth(asRecord(raw).oauth);
}

export function normalizeOauthStart(raw: unknown): McpOauthStartResult {
  const body = asRecord(raw);
  return {
    mode: asOauthMode(body.mode) ?? 'callback',
    authorizeUrl: asString(body.authorizeUrl),
    redirectUri: asNullableString(body.redirectUri),
    state: asNullableString(body.state),
    expiresAt: asNullableString(body.expiresAt),
    authorizationServer: asNullableString(body.authorizationServer),
    resource: asNullableString(body.resource),
    reason: asNullableString(body.reason),
  };
}

export function normalizeOauthSaveResult(raw: unknown): McpOauthSaveResult {
  const body = asRecord(raw);
  return { ok: asBool(body.ok, true), oauth: normalizeExternalOauth(body.oauth) };
}

function normalizeExternalTool(raw: unknown): ExternalMcpTool | null {
  const item = asRecord(raw);
  const name = asString(item.name);
  if (!name) return null;
  const schema = item.inputSchema;
  return {
    name,
    description: asString(item.description),
    inputSchema: schema && typeof schema === 'object' && !Array.isArray(schema)
      ? (schema as Record<string, unknown>)
      : undefined,
  };
}

export function normalizeExternalServer(raw: unknown): ExternalMcpServer {
  const item = asRecord(raw);
  const name = asString(item.name) || asString(item.id);
  const tools = Array.isArray(item.tools)
    ? item.tools.map(normalizeExternalTool).filter((t): t is ExternalMcpTool => t !== null)
    : [];
  return {
    id: asString(item.id, name),
    name,
    category: asString(item.category, '自定义'),
    command: asString(item.command),
    transport: asString(item.transport, 'HTTP'),
    toolsCount: asNumber(item.toolsCount, tools.length),
    tools,
    todayCalls: asNumber(item.todayCalls),
    status: asString(item.status, '未测试'),
    enabled: asBool(item.enabled),
    hasAuthToken: asBool(item.hasAuthToken),
    authTokenMasked: asString(item.authTokenMasked),
    lastLatencyMs: typeof item.lastLatencyMs === 'number' ? item.lastLatencyMs : null,
    lastError: typeof item.lastError === 'string' && item.lastError ? item.lastError : null,
    lastCheckedAt: typeof item.lastCheckedAt === 'string' && item.lastCheckedAt ? item.lastCheckedAt : null,
    oauth: normalizeExternalOauth(item.oauth),
    scope: asItemScope(item.scope),
    ownerUserId: asNullableString(item.ownerUserId),
  };
}

export function normalizeExternalMcpList(raw: unknown): ExternalMcpList {
  const body = asRecord(raw);
  const items = Array.isArray(body.items) ? body.items.map(normalizeExternalServer) : [];
  const summary = asRecord(body.summary);
  return {
    items,
    total: asNumber(body.total, items.length),
    summary: {
      connectedCount: asNumber(summary.connectedCount, items.filter((s) => s.enabled && s.status === '已连接').length),
      totalCount: asNumber(summary.totalCount, items.length),
      availableTools: asNumber(
        summary.availableTools,
        items.filter((s) => s.enabled && s.status === '已连接').reduce((sum, s) => sum + s.toolsCount, 0),
      ),
      todayCalls: asNumber(summary.todayCalls, items.reduce((sum, s) => sum + s.todayCalls, 0)),
      avgLatencyMs: typeof summary.avgLatencyMs === 'number' ? summary.avgLatencyMs : null,
    },
  };
}

export function normalizeExternalMcpTest(raw: unknown): ExternalMcpTestResult {
  const body = asRecord(raw);
  const tools = Array.isArray(body.tools)
    ? body.tools.map(normalizeExternalTool).filter((t): t is ExternalMcpTool => t !== null)
    : [];
  return {
    ok: asBool(body.ok),
    serverId: asString(body.serverId),
    transport: asString(body.transport),
    toolsCount: asNumber(body.toolsCount, tools.length),
    tools,
    latencyMs: typeof body.latencyMs === 'number' ? body.latencyMs : null,
    status: asString(body.status),
    message: typeof body.message === 'string' ? body.message : undefined,
  };
}

function normalizeTool(raw: unknown): PlatformMcpTool {
  const item = asRecord(raw);
  return {
    name: asString(item.name),
    mcpName: asString(item.mcpName),
    mode: asString(item.mode, '读'),
    description: asString(item.description),
    exposed: asBool(item.exposed, true),
    domain: asString(item.domain),
  };
}

export function normalizePlatformMcpState(raw: unknown): PlatformMcpState {
  const body = asRecord(raw);
  const tools = Array.isArray(body.tools) ? body.tools.map(normalizeTool) : [];
  const clientConfig = body.clientConfig;
  const endpoint = asString(body.endpoint);
  const rawOauthConfig = body.oauthClientConfig;
  const fallbackOauthConfig = endpoint
    ? { mcpServers: { wharttest: { type: 'streamable-http', url: endpoint } } }
    : null;
  return {
    enabled: asBool(body.enabled),
    endpoint,
    transport: asString(body.transport),
    authType: asString(body.authType, 'OAuth 2.1 / Bearer Token'),
    rateLimitPerMin: asNumber(body.rateLimitPerMin),
    scope: asString(body.scope),
    maskedToken: asString(body.maskedToken),
    tools,
    exposedCount: asNumber(body.exposedCount, tools.filter((t) => t.exposed).length),
    totalToolsCount: asNumber(body.totalToolsCount, tools.length),
    clientConfig:
      clientConfig && typeof clientConfig === 'object' ? JSON.stringify(clientConfig, null, 2) : '',
    oauthClientConfig:
      rawOauthConfig && typeof rawOauthConfig === 'object'
        ? JSON.stringify(rawOauthConfig, null, 2)
        : fallbackOauthConfig
          ? JSON.stringify(fallbackOauthConfig, null, 2)
          : '',
  };
}

function asGrantStatus(value: unknown): PlatformMcpGrantStatus {
  return value === 'revoked' || value === 'expired' ? value : 'active';
}

export function normalizePlatformMcpGrant(raw: unknown): PlatformMcpGrant {
  const item = asRecord(raw);
  return {
    id: asString(item.id),
    clientId: asString(item.clientId),
    clientName: asString(item.clientName) || asString(item.clientId),
    authType: asString(item.authType, 'oauth'),
    scope: asString(item.scope, 'mcp:tools'),
    allowedTools: Array.isArray(item.allowedTools)
      ? item.allowedTools.filter((name): name is string => typeof name === 'string')
      : [],
    userId: asString(item.userId),
    userName: asString(item.userName),
    userEmail: asString(item.userEmail),
    tokenPrefix: asString(item.tokenPrefix),
    status: asGrantStatus(item.status),
    createdAt: asString(item.createdAt),
    lastUsedAt: asString(item.lastUsedAt),
    expiresAt: asString(item.expiresAt),
    revokedAt: asString(item.revokedAt),
    revokedBy: asString(item.revokedBy),
  };
}

export function normalizePlatformMcpGrantList(raw: unknown): PlatformMcpGrantList {
  const body = asRecord(raw);
  const items = Array.isArray(body.items)
    ? body.items.map(normalizePlatformMcpGrant).filter((item) => Boolean(item.id))
    : [];
  return {
    items,
    canManageAll: asBool(body.canManageAll),
    activeCount: asNumber(
      body.activeCount,
      items.filter((item) => item.status === 'active').length,
    ),
    scope: body.scope === 'all' ? 'all' : 'mine',
  };
}

export function normalizePlatformMcpTest(raw: unknown): PlatformMcpTestResult {
  const body = asRecord(raw);
  const exposed = Array.isArray(body.exposedTools)
    ? body.exposedTools.filter((name): name is string => typeof name === 'string')
    : [];
  return {
    ok: asBool(body.ok),
    endpoint: asString(body.endpoint),
    transport: asString(body.transport),
    exposedTools: exposed,
    latencyMs: typeof body.latencyMs === 'number' ? body.latencyMs : null,
  };
}

export function normalizePlatformMcpToken(raw: unknown): PlatformMcpTokenResult {
  const body = asRecord(raw);
  return {
    rawToken: asString(body.rawToken),
    maskedToken: asString(body.maskedToken),
    regeneratedAt: asString(body.regeneratedAt),
  };
}
